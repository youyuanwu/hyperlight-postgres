from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import evaluate
import postgres
import recovery
import read_benchmark
import runtime
import storage


class WiringTests(unittest.TestCase):
    def test_runtime_bundle_inputs_are_shared_but_postgres_package_inputs_are_version_local(self):
        runtime_inputs, host_inputs, package_inputs = [], [], []
        with patch.object(runtime, "digest", return_value="sha256"):
            for major in ("16", "17", "18", "19"):
                with patch.object(runtime, "VERSION_DIR", runtime.HERE.parent / f"pg{major}"):
                    runtime_inputs.append(runtime.build_inputs())
                    host_inputs.append(storage.host_inputs())
                    package_inputs.append((postgres.inputs(), storage.inputs()))
            self.assertEqual(runtime_inputs[0], runtime_inputs[1])
            self.assertEqual(host_inputs[0], host_inputs[1])
            self.assertNotEqual(package_inputs[0], package_inputs[1])
            self.assertEqual(runtime_inputs[0], runtime_inputs[2])
            self.assertEqual(host_inputs[0], host_inputs[2])
            self.assertNotEqual(package_inputs[0], package_inputs[2])
            self.assertNotEqual(package_inputs[1], package_inputs[2])
            self.assertEqual(runtime_inputs[0], runtime_inputs[3])
            self.assertEqual(host_inputs[0], host_inputs[3])
            for inputs in package_inputs[:3]:
                self.assertNotEqual(inputs, package_inputs[3])
            self.assertNotIn("postgres", runtime_inputs[0]["sources"])
            with patch.dict(runtime.os.environ, {"HL_PG_USE_SCCACHE": "1"}):
                cached = runtime.build_inputs()
            with patch.dict(runtime.os.environ, {"HL_PG_USE_SCCACHE": "0"}):
                uncached = runtime.build_inputs()
            self.assertNotEqual(cached, uncached)

    def test_root_and_version_makefiles_route_to_the_shared_implementation(self):
        repository = runtime.HERE.parent
        commands = [(directory, selection) for major in ("16", "17", "18", "19")
                    for directory, selection in ((repository, [f"PG={major}"]),
                                                 (repository / f"pg{major}", []))]
        for directory, selection in commands:
            result = subprocess.run(["make", "--no-print-directory", "-n", "-C", str(directory),
                                     *selection, "pg-native", "validate-built"],
                                    capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f'"{runtime.HERE / "postgres.py"}" build-native', result.stdout)
            self.assertIn(f'"{runtime.HERE / "runtime.py"}" test-native-built', result.stdout)
            self.assertIn(f'"{runtime.HERE / "read_benchmark.py"}" test', result.stdout)
        result = subprocess.run(["make", "-C", str(repository), "PG=99", "pg-native"],
                                capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unsupported PostgreSQL version", result.stderr)

    def test_clean_removes_builds_and_databases_but_preserves_sources(self):
        repository = runtime.HERE.parent
        # Newer Cargo releases require this standard cache tag before cleaning.
        cache_tag = "Signature: 8a477f597d28d172789f06886806bc55\n"
        for selection, cleaned, verbose in (([], {"16", "17", "18", "19"}, False),
                                            (["-C", "pg17"], {"17"}, False),
                                            (["V=1"], {"16", "17", "18", "19"}, True),
                                            (["-C", "pg17", "V=1"], {"17"}, True)):
            with self.subTest(selection=selection), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                (root / "shared").mkdir()
                (root / "Cargo.toml").write_text(
                    '[package]\nname = "clean-fixture"\nversion = "0.1.0"\n'
                    'edition = "2021"\n[lib]\npath = "lib.rs"\n[workspace]\n')
                (root / "lib.rs").touch()
                for name in ("Makefile", "shared/Makefile", "shared/runtime.py"):
                    shutil.copy2(repository / name, root / name)
                preserved, outputs = [], {}
                for major in ("16", "17", "18", "19"):
                    directory = root / f"pg{major}"
                    directory.mkdir()
                    shutil.copy2(repository / f"pg{major}/Makefile", directory / "Makefile")
                    (directory / "sources.toml").write_text(f'[postgres]\nversion = "{major}.1"\n')
                    work = directory / "target/postgres-experiment"
                    kept = [work / "sources/postgresql.tar.bz2",
                            work / "sources/postgres-native/source.c",
                            work / "sources/postgres-guest/patched.c",
                            work / "postgres-patches.json",
                            work / "postgres-native-build/config.status",
                            work / "postgres-guest-build/config.status"]
                    removed = [work / "cargo/release/hluk", work / "kernel-build/kernel",
                               work / "postgres-native-build/server.o",
                               work / "postgres-guest-build/server.o", work / "native-pg/bin/postgres",
                               work / "phase2/rootfs/postgres", work / "phase3/storage/pgdata/PG_VERSION",
                               work / "phase3/password", work / "phase4/native-pgdata/PG_VERSION",
                               work / "phase5/query-client", directory / "target/validation.log"]
                    for path in kept + removed:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(str(path))
                    (work / "cargo/CACHEDIR.TAG").write_text(cache_tag)
                    for kind in ("native", "guest"):
                        (work / f"postgres-{kind}-build/GNUmakefile").write_text(
                            ".PHONY: clean\nclean:\n\trm -f server.o\n")
                    preserved.extend(kept)
                    outputs[major] = removed
                preserved.extend([root / "shared/target/sources/hyperlight-unikraft/edited.rs",
                                  root / "shared/target/unikraft-patches.json"])
                for path in preserved[-2:]:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(str(path))
                (root / "target").mkdir()
                (root / "target/CACHEDIR.TAG").write_text(cache_tag)
                (root / "target/workspace-binary").touch()
                outside = root / "outside"
                outside.mkdir()
                (outside / "keep").touch()
                link = root / "pg17/target/postgres-experiment/external"
                link.symlink_to(outside, target_is_directory=True)

                for iteration in range(2):
                    result = subprocess.run(["make", "--no-print-directory", *selection, "clean"],
                                            cwd=root, capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    if not verbose:
                        self.assertEqual(result.stdout, "")
                        self.assertEqual(result.stderr, "")
                    for path in preserved:
                        self.assertEqual(path.read_text(), str(path))
                    for major, paths in outputs.items():
                        for path in paths:
                            self.assertEqual(path.exists(), major not in cleaned, str(path))
                        if verbose and major in cleaned:
                            work = root / f"pg{major}/target/postgres-experiment"
                            for kind in ("native", "guest"):
                                self.assertIn(f"+ make -C {work / f'postgres-{kind}-build'} clean",
                                              result.stdout)
                            if iteration == 0:
                                self.assertIn(f"--target-dir {work / 'cargo'}", result.stdout)
                    if verbose and iteration == 0:
                        self.assertIn("+ cargo clean --frozen --manifest-path", result.stdout)
                        if len(cleaned) > 1:
                            self.assertIn(f"--target-dir {root / 'target'}", result.stdout)
                    self.assertEqual((root / "target").exists(), len(cleaned) == 1)
                    self.assertFalse(link.is_symlink())
                    self.assertTrue((outside / "keep").is_file())

    def test_input_fingerprints_use_current_script_names(self):
        with patch.object(runtime, "digest", return_value="sha256"):
            for inputs, expected in (
                    (postgres.inputs, {"runtime.py", "postgres.py"}),
                    (storage.inputs, {"runtime.py", "postgres.py", "storage.py"})):
                scripts = {Path(path).name for path in inputs() if Path(path).suffix == ".py"}
                self.assertEqual(scripts, expected)
                self.assertIn(str(runtime.VERSION_DIR / "sources.toml"), inputs())
                self.assertIn(str(runtime.HERE / "sources.toml"), inputs())
                self.assertIn(str(runtime.VERSION_DIR / "Makefile"), inputs())
            runtime_files = runtime.build_inputs()["files"]
            self.assertEqual({Path(path).name for path in runtime_files if Path(path).suffix == ".py"},
                             {"runtime.py"})
            self.assertNotIn(str(runtime.VERSION_DIR / "sources.toml"), runtime_files)
            self.assertIn(str(runtime.HERE / "sources.toml"), runtime_files)
            self.assertNotIn(str(runtime.VERSION_DIR / "Makefile"), runtime_files)

    def test_all_validation_commands_load(self):
        for module in (runtime, postgres, storage, recovery, evaluate, read_benchmark):
            with self.subTest(command=module.__name__):
                result = subprocess.run([sys.executable, "-B", module.__file__, "--help"],
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage:", result.stdout)


if __name__ == "__main__":
    unittest.main()
