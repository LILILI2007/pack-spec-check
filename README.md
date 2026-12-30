# Pack Spec Check

Check an npm tarball before publishing it. A dependency that works inside
a monorepo can still point to a local file or an unresolved workspace
when a consumer installs the package. A second manifest inside a build
directory can have different dependency values from the root manifest.
See [Module Federation #4603](https://github.com/module-federation/core/issues/4603)
and [npm #8181](https://github.com/npm/cli/issues/8181).

## Run

Download and extract the source ZIP from Releases. Copy
`pack_spec_check.py` anywhere. Use Python 3.9+ with the standard library.
The scanner reads the gzip tarball directly. It does not install packages,
extract files, execute package scripts or access the network.

```sh
python pack_spec_check.py example-1.0.0.tgz
python pack_spec_check.py example-1.0.0.tgz --nested --json
python pack_spec_check.py example-1.0.0.tgz --allow-bundled-files
```

Use the artifact from your actual release process. To try a controlled
failure, save this as `package.json` in an empty folder.

```json
{"name":"spec-fixture","version":"1.0.0","dependencies":{"dep-fixture":"workspace:*"}}
```

Run `npm pack --offline --ignore-scripts` in that folder. Then run
`python path/to/pack_spec_check.py spec-fixture-1.0.0.tgz` with the
actual path to your copy. Expect exit 1 and output like this.

```text
'package/package.json' dependencies 'dep-fixture' workspace bundle-declared=False adjacent-manifest=False
Manifests: 1 Checked: 1 Allowed: 0 Findings: 1
```

Review the packing step. Use a release process that rewrites workspace
references to published versions, or remove unintended manifests from
the artifact. Repack and test in a clean consumer project.

## What the report means

* By default the scanner checks `package/package.json`. Add `--nested`
  to include all nested package.json files, including examples and bundled
  packages. Some may be irrelevant to consumer installs.
* Each string in dependencies, optionalDependencies and peerDependencies
  is checked independently. Development dependencies are ignored.
  Findings cover workspace:, catalog:, link:, portal:, patch:, file:,
  common local path forms and bare .tgz, .tar.gz and .tar names.
  Registry ranges, Git references and remote URLs are outside scope.
  Classification uses spelling, so ambiguous shorthand can be misclassified.
* JSON includes manifest and checked counts, allowed count and findings.
  Each finding gives the manifest path, field, dependency name, kind,
  bundle declaration and presence of an adjacent
  `node_modules/<dependency>/package.json`. Raw dependency values are
  omitted. Names, paths and error diagnostics may still be sensitive.
* Exit 0 means no remaining findings, 1 means review findings and 2
  means a usage or inspection error. A finding alone cannot predict
  installation failure. The default scan does not resolve the dependency graph.

## Verify the bundles before publishing

An npm pack run can succeed even when a declared dependency is absent
from the tarball. See [npm #6249](https://github.com/npm/cli/issues/6249).
Check the actual archive without extracting or installing it.

```sh
python pack_spec_check.py my-cli-1.0.0.tgz --check-bundles --json
```

For example, if the root manifest declares
`"bundleDependencies": ["is-number"]` but the tarball lacks
`package/node_modules/is-number/package.json`, expect exit 1 with
`missing-bundle`. Install the intended production dependencies in a clean
build directory, review the resulting archive and repeat the check.
If a dependency is intentionally external, correct the bundle declaration.

* The check counts distinct root bundle names in `bundles_checked`.
  An explicit list includes every named package, even optional ones.
  Boolean true expands the keys of dependencies. False checks none.
  bundleDependencies takes precedence over bundledDependencies.
* Scoped names use the complete path, including the scope. An alias uses
  the installed directory name. A manifest elsewhere cannot satisfy it.
* With --check-bundles alone, only root declarations are checked. Nested packages
  may share hoisted dependencies. This checks the presence of regular
  manifest entries, without checking versions, payloads or transitive
  dependencies. Add --nested to parse their JSON and scan local specs.
* Missing bundles and local references are separate findings. A missing
  file: bundle can produce both, even with --allow-bundled-files.

## Check transitive dependencies for offline use

A packed dependency can itself depend on a package missing from the
archive. For example, if a bundle includes is-odd 3.0.1 without its
required is-number dependency, npm 11.16.0 can install the tarball
offline successfully even though Node cannot resolve is-number from
is-odd. To check the packed dependency tree before distribution, run

```sh
python pack_spec_check.py my-cli-1.0.0.tgz --bundle-tree --json
```

This includes --check-bundles. Starting at those direct bundles, the
scanner visits each reachable package location once. It checks dependencies
except names also listed in optionalDependencies. The nearest package
manifest wins, searching node_modules directories up to the archive root.
An unrelated copy in a sibling package cannot satisfy the check.
Missing entries produce missing-transitive with the requiring manifest
and dependency name. A registry install may supply missing packages, so
use this check when the bundle should contain its own required dependencies.

JSON bundle_packages counts visited package locations and bundle_edges
counts required dependency references from them, including missing ones.
The manifests count includes all parsed package.json files under the
root node_modules, even unreachable ones. Invalid JSON there is an input
error. Use --nested to also scan nested specs for local references.

This is a presence check. It skips peer-only and development dependencies
and starts only at declared bundles. It cannot verify version compatibility,
package entry points, platform requirements, install scripts or offline
installation. Test in a clean consumer with an empty cache as well.

## Reproduce a workspace omission

In a new empty directory save this as package.json.

```json
{"name":"workspace-test","private":true,"workspaces":["packages/*"]}
```

Create packages/a/package.json with these contents.

```json
{
  "name": "sample-a",
  "version": "1.0.0",
  "dependencies": {"is-number": "7.0.0"},
  "bundledDependencies": ["is-number"]
}
```

With pack_spec_check.py in the workspace root, run

```sh
npm install --ignore-scripts --no-audit --no-fund
npm pack -w sample-a --ignore-scripts
python pack_spec_check.py sample-a-1.0.0.tgz --check-bundles
```

On Windows with npm 11.16.0 and a populated offline cache, the package
was hoisted to the workspace root. The archive contained only the root
manifest. The scanner returned 1 and reported missing-bundle. Installing
the archive in a separate consumer succeeded, but resolving is-number
from sample-a failed with MODULE_NOT_FOUND. See [npm #3466](https://github.com/npm/cli/issues/3466).
Other npm versions and layouts may produce a complete archive.

As a control, copy just packages/a/package.json to a fresh directory
outside the workspace. Run the same install there and use
`npm pack --ignore-scripts` without -w. Recheck that archive with the
same scanner. In this example the scan returned 0 and consumer resolution
succeeded. For real releases, keep the required build outputs and verify
dependency versions, workspace references and lifecycle requirements
before using a separate staging directory.

## Intentional bundles

With npm 11.16.0 on Windows, offline installation of a synthetic tarball
failed with ENOENT for a missing local file dependency. Including the
dependency in the bundle allowed the same reference to install.
Use `--allow-bundled-files` to skip file: entries in dependencies and
optionalDependencies when both a bundle declaration and the adjacent
manifest are present. The skipped count appears as `allowed`. The check
recognizes bundleDependencies and bundledDependencies, including boolean
true. Manifest presence does not establish package identity, completeness
or compatibility. Hoisted copies are not inferred.

## Check packed Node commands

Build tools can change the first bytes of a command before packing.
See this [MCP server startup report](https://github.com/Markgatcha/universal-mcp-toolkit/issues/18)
for a missing interpreter line. In a local test, a UTF-8 BOM before
the shebang passed publint 0.3.25 in strict mode but caused a syntax
error in Node 24.18.0 after installation.

```sh
python pack_spec_check.py example-1.0.0.tgz --node-bins --json
```

Use this opt-in policy for packages whose root package.json declares
Node commands in `bin` (string or object). Each target must be a regular
file beginning at byte zero with the exact line `#!/usr/bin/env node`.
LF, CRLF and end of file are accepted. CRLF worked in the tested npm
11.16.0 Windows installation. Prefer LF for direct Unix execution.

Use `--portable-node-bins` instead of `--node-bins` to also flag a CRLF
first line as `crlf-shebang`. For example, run
`python pack_spec_check.py example-1.0.0.tgz --portable-node-bins --json`.
Some installers fix this line while other launch paths can pass the carriage
return to env as part of the program name (see [vlt #2405](https://github.com/vltpkg/vltpkg/issues/2405)).
Set LF in the generator or use `bin/*.js text eol=lf` in `.gitattributes`,
check the actual working tree, then rebuild and inspect the new tarball.
CRLF in the script body is fine. This flag checks bytes, not execute bits
or the availability of Node.

* Fix `bin-bom`, `empty-bin` or `missing-shebang` in generated files
  before packing. Check build output and package file selection for
  `missing-bin`. Links and manifest targets report `non-file-bin` and
  `manifest-bin` respectively.
* Other interpreters and custom flags produce `other-shebang`. Those
  commands can be valid outside this policy. Duplicate archive paths
  and noncanonical targets are input errors in this mode.
* JSON includes `bins_checked` and each bin finding has `command`,
  `target`, `manifest`, `field` and `kind`. No bin declaration means
  zero checks. Nested commands and directories.bin are outside scope.
  Passing does not verify script syntax, permissions or runtime behavior.

## Check packaged skill documentation

```sh
python pack_spec_check.py example-1.0.0.tgz --skill-links --json
```

A link can work in the repository while npm excludes its target.
See [ae-cli #1](https://github.com/ThinkingAIAgenticEngine/ae-cli/issues/1).
Check `skill_documents` and `skill_links_checked` for coverage. Zero is
allowed. Each finding gives the archive source, one-based line and decoded
target. For example, from `skills/db/SKILL.md`, `[help](../../docs/db.md)`
requires a regular file at `package/docs/db.md`. For `missing-skill-doc`,
check path case, directory depth and npm file selection. For
`outside-package`, move the document inside the package or use a public URL.

This lightweight check scans UTF-8 Markdown under `package/skills/<name>/`
including nested reference pages. It checks simple single-line inline
relative links and images ending in .md, ignoring queries and fragments.
Simple code spans and fenced examples are skipped. Absolute URLs, root
paths, reference-style links, titles, parentheses in destinations, HTML
and anchor validation are outside scope. Complex Markdown, comments and
indented examples can cause missed or extra findings. No check for a
missing skill directory or for installers that copy only part of the package.
Use canonical archives with unique paths. Limits are 1 MiB per skill
document, 16 MiB across documents and 20,000 checked links.

## Test ESM and CommonJS exports against a tarball

A wildcard can match some packed files while one documented import
resolves to the wrong case. Windows can accept that import locally.
For an example involving explicit exports see
[Athenna Common #187](https://github.com/AthennaIO/Common/issues/187).

```sh
python pack_spec_check.py example-1.0.0.tgz --probe-import . --probe-import ./helpers/enum --json
```

Requires a trusted Node.js 22+ on PATH and an explicit root `exports`
map or target. Pass the public subpath as used by a consumer, omitting
the package name. For example, for `import "example/helpers/enum"`
use `./helpers/enum`. Repeat for up to 256 concrete requests per mode. Use
ASCII letters, digits, underscores, dots, @, plus, hyphens and slashes.
Paths must have nonempty components and cannot traverse directories.

For a wildcard export with a separate development build, check a
documented subpath in both builds. A partial build may include
`dev/a.js` but omit `dev/b.js` even when both exist under `dist/`.

```sh
python pack_spec_check.py example-1.0.0.tgz --probe-import ./b
python pack_spec_check.py example-1.0.0.tgz --probe-import ./b --condition development --json
```

A package may ship its ESM entry but omit its CommonJS build. For
example, with `{"exports":{"import":"./index.mjs","require":"./index.cjs"}}`
and only `index.mjs` packed, this reports `require-missing` for
`package/index.cjs` and exits 1.

```sh
python pack_spec_check.py example-1.0.0.tgz --probe-import . --probe-require . --json
```

Each `--condition NAME` adds a [Node condition](https://nodejs.org/api/packages.html#resolving-user-conditions)
to all probes in the invocation. Multiple flags activate together.
Export key order controls priority. Node's other built-in conditions remain
active, so adding `browser` does not simulate a bundler. Use up to 32
names of 1–64 ASCII characters, starting with a letter and continuing
with letters, digits, dots, underscores or hyphens. JSON includes
`conditions` only when extra names are supplied.

The scanner writes a temporary package.json containing only a synthetic
name and the exports value. It runs its own Node helper with
`import.meta.resolve` under the selected conditions, then compares
the resulting path against regular files in the archive. No package
code runs. No archive member is unpacked. Use trusted local npm packs.

For `--probe-require` the helper models CommonJS export selection by
enabling `require` and masking `import` keys unless explicitly enabled
with `--condition import`. This preserves the selected target path even
when the file is absent. It does not load the target or check whether
the module format works with your runtime.

* `import-case` or `require-case` lists case-folded alternatives. Fix the export target
  or documented spelling and repack.
* `import-missing` or `require-missing` means no matching regular file was packed.
* `not-exported` means Node rejected that public subpath.

JSON includes `imports_checked` and/or `requires_checked` for the requested modes. Resolution errors such as invalid
targets, unsupported input and unavailable Node give exit 2. This
checks only the requested paths. CommonJS, actual
module evaluation, transitive imports and legacy main resolution are
outside scope. Node version and platform can affect resolution.

## Verify WebAssembly assets in the published tarball

A JavaScript entry point can resolve even when the WebAssembly file
it loads was left out of the package. See [rapid-fuzzy #715](https://github.com/derodero24/rapid-fuzzy/issues/715)
and [syntaqlite #189](https://github.com/LalitMaganti/syntaqlite/issues/189).
Run this on the tarball from your release build using a trusted Node.js
on PATH with the WebAssembly features you target.

~~~sh
python pack_spec_check.py example-1.0.0.tgz --require-wasm dist/core.wasm --json
~~~

Repeat the option for each required module. Supply exact package-relative
paths with forward slashes, without a leading `./` or `package/`. The
scanner checks regular archive members and sends their bytes to Node's
[WebAssembly.validate](https://developer.mozilla.org/en-US/docs/WebAssembly/Reference/JavaScript_interface/validate_static)
without instantiating the module. It never consults the build directory.
The JSON count `wasm_checked` includes every requested path.

* Exit 1 findings include `missing-wasm`, `wasm-case` (only a differently
  cased file exists), `not-regular` and `invalid-or-unsupported-wasm`.
  For the last finding, check for placeholder text, truncated files or
  features unavailable in the selected Node runtime.
* Exit 2 covers invalid inputs, duplicate archive paths, missing Node,
  validator failures and limits. Use up to 16 unique .wasm paths and
  64 MiB of selected files in total. Each Node process has 15 seconds.

A valid module may still export the wrong API or require unavailable
imports. Test the installed package in the intended runtime as well.

## Catch files lost during installation

Run this before publishing packages built from hard-linked staging
trees or bundled dependencies. See [npm #7608](https://github.com/npm/cli/issues/7608).

~~~sh
python pack_spec_check.py my-package-1.0.0.tgz --archive-links --json
~~~

This optional strict policy flags every tar hard link and symbolic link,
including nested dependencies. Each archive-link finding shows the raw
path, target and kind (hardlink or symlink). The archive_links count
includes both kinds. No target is followed. Duplicate member names in
this mode or links at package.json paths cause exit 2.

In a Windows test with npm 11.16.0, npm pack stored alias.js as a regular
file and index.js as a hard link to it. An offline install succeeded but
requiring the index.js subpath failed with MODULE_NOT_FOUND. Different
installers may behave differently. Stage independent regular files for
paths consumers need, repack and inspect the new tarball. Identical
contents in separate regular entries are fine. Also test direct imports
in a fresh consumer because a successful package root import can hide
a missing file.

## Detect file losses after changing packers

Keep a known good tarball before switching npm versions. For example,
[npm #10260](https://github.com/npm/cli/issues/10260) reports that
route names like [slug].js can disappear when packing with a glob.

~~~sh
python pack_spec_check.py candidate.tgz --baseline previous.tgz --json
~~~

Both archives need the same nonempty root package name and unique
member paths. Versions may differ. Each regular file in the baseline
must still be a regular file at the exact same case-sensitive path,
including files in bundled dependencies. Paths are literal. Brackets
and braces have no special meaning. The baseline_files count includes
package/package.json. Missing paths give missing-file findings and
replacements such as hard links give became-non-file. Either triggers
exit 1. Bad inputs including mismatched names give exit 2.

New paths and content changes alone pass the baseline comparison.
The other requested checks and normal dependency checks still apply to
the candidate. Use npm diff to inspect edits. Review intentional removals
before adopting a new baseline. This cannot detect a path already absent
from both archives or guarantee that imports work after installation.

## Check your first release against the build directory

When both archives omit the same route, compare with the built files
directly. For a package that should ship every JavaScript and Vue file
from ./build under dist, run

~~~sh
python pack_spec_check.py candidate.tgz --require-tree ./build dist --suffix .js --suffix .vue --json
~~~

A local build/blog/[slug].js requires a regular archive entry named
package/dist/blog/[slug].js. Use a dot for the package root. The prefix
uses forward slashes. Selection is recursive and case sensitive, including
hidden files. Suffixes are literal endings. Omit them to require all files.
This models your release requirements independently of npm ignore rules.
By default only paths are checked and extra archive entries are allowed.

To catch stale output under the right filename, compare against a fresh
build kept separate from the directory used to pack the candidate.
For an example of how stale JavaScript can change a return value, see
[jmri-client #19](https://github.com/yamanote1138/jmri-client/issues/19).

~~~sh
python pack_spec_check.py candidate.tgz --require-tree ./fresh dist --suffix .js --tree-bytes --json
~~~

This compares fresh/index.js with package/dist/index.js byte for byte.
Differences give a content-mismatch finding and exit 1. JSON includes
tree_bytes set to true in this mode. The tool reads the files directly
without executing them. Line endings, embedded timestamps and generated
paths count as differences. Select deterministic files and use the same
build settings. Comparing two stale copies cannot detect a missed build.
Selected package.json files are limited to 1 MiB each.

Deleting a source file can leave its compiled output behind, as in
[pr-evidence #54](https://github.com/debrine/pr-evidence/issues/54).
Use a clean reference build to reject leftover files too.

~~~sh
python pack_spec_check.py candidate.tgz --require-tree ./fresh dist --suffix .js --no-extra-files --tree-bytes --json
~~~

An extra dist/old.js gives an unexpected-file finding and exit 1.
The JSON field unexpected_files counts extra regular files under the
selected prefix with the selected suffixes. Here dist/old.js.map and
other/old.js are outside that scope. Omit --tree-bytes to compare just
the file lists. With a dot prefix and no suffixes, include package.json
and other npm-added files in the reference. Use --archive-links for links.

The staged_files count covers selected regular files. Missing names
and non-regular replacements give staging findings and exit 1. Empty
selections, duplicate archive paths, special files, links or Windows
reparse points encountered in staging, and trees above 100,000 entries
give exit 2. Use a stable, trusted build tree with trusted parent paths.
Mounts may be crossed. Review reported filenames before sharing.

## Limits and tests

Use trusted npm pack output with canonical package/ paths. The scanner
rejects duplicate manifest paths, links at manifest paths and duplicate
JSON keys in selected manifests. Limits include 100,000 entries, a 512 MiB
archive offset, 1 MiB per selected manifest and 16 MiB total selected
manifest bytes. Apply external resource limits for untrusted input.

Run `python -m unittest -v` from the source directory. Tested on Windows
with Python 3.9, 3.11, 3.12 and 3.14. MIT license.
