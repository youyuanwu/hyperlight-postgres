#!/usr/bin/env python3
"""PostgreSQL builds, RAM-backed guest packaging, and two-session SQL validation."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import shutil
import socket
import subprocess
import sys
import tarfile
import time

import runtime

HERE = runtime.HERE
WORK = runtime.WORK
DATA = WORK / "ram-postgres"
NATIVE_SOURCE = WORK / "sources/postgres-native"
GUEST_SOURCE = WORK / "sources/postgres-guest"
NATIVE = WORK / "native-pg"
ROOTFS = DATA / "rootfs"
PROFILE = HERE / "rootfs/ram-only.conf"
PORT = 55432
CONTROL_PORT = 55433
BUDGET = 512 * 1024**2
FLAGS = ["--without-icu", "--without-readline", "--without-zlib",
         "--without-lz4", "--without-zstd", "--without-openssl"]


def prepare_sources():
    runtime.require_source_build()
    spec = runtime.pins()["postgres"]
    archive = WORK / "sources" / f"postgresql-{spec['version']}.tar.bz2"
    if runtime.digest(archive) != spec["sha256"]:
        raise RuntimeError("PostgreSQL source archive checksum mismatch")
    for source in (NATIVE_SOURCE, GUEST_SOURCE):
        if not source.exists():
            source.mkdir()
            with tarfile.open(archive) as tar:
                prefix = f"postgresql-{spec['version']}/"
                for member in tar.getmembers():
                    if member.name == prefix[:-1]:
                        continue
                    if not member.name.startswith(prefix):
                        raise RuntimeError("Unexpected PostgreSQL archive layout")
                    member.name = member.name[len(prefix):]
                    tar.extract(member, source, filter="data")
        if not (source / ".git").exists():
            runtime.run(["git", "init", "-q"], cwd=source)
            runtime.run(["git", "add", "."], cwd=source)
            runtime.run(["git", "-c", "user.name=Experiment source import",
                        "-c", "user.email=experiment@localhost", "commit", "-q",
                        "-m", f"Import verified PostgreSQL {spec['version']} source archive",
                        "-m", "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>"],
                       cwd=source)
    native_tree = runtime.run(["git", "rev-parse", "HEAD^{tree}"],
                            cwd=NATIVE_SOURCE, capture=True).strip()
    guest_tree = runtime.run(["git", "rev-parse", "HEAD^{tree}"],
                           cwd=GUEST_SOURCE, capture=True).strip()
    if native_tree != guest_tree:
        raise RuntimeError("Native and guest source baselines differ")
    runtime.run(["git", "diff", "--exit-code", "HEAD"], cwd=NATIVE_SOURCE)
    runtime.prepare_patch_target("postgres", GUEST_SOURCE)
    return native_tree


def configure_args(guest):
    source = GUEST_SOURCE if guest else NATIVE_SOURCE
    prefix = "/usr/local" if guest else str(NATIVE)
    cflags = "-O2 -std=gnu17 -march=x86-64"
    args = [source / "configure", f"--prefix={prefix}", *FLAGS, f"CFLAGS={cflags}"]
    compiler = runtime.compiler_args("musl-gcc" if guest else "gcc")
    if guest or compiler[0] == "sccache":
        args.append(f"CC={' '.join(compiler)}")
    if guest:
        args.extend(["CPPFLAGS=-DEXEC_BACKEND -DHYPERLIGHT_UNIKRAFT",
                     "--disable-rpath", "--disable-cassert", "--enable-depend"])
    return args


def postgres_inputs(guest):
    source = GUEST_SOURCE if guest else NATIVE_SOURCE
    return {"configure": list(map(str, configure_args(guest)[1:])),
              "source_tree": runtime.run(["git", "rev-parse", "HEAD^{tree}"],
                                       cwd=source, capture=True).strip(),
              "patches": [{"name": p.name, "sha256": runtime.digest(p)}
                          for p in runtime.patch_files("postgres")] if guest else []}


def installed_hashes(guest):
    directory = DATA / "guest-install/usr/local" if guest else NATIVE
    if not (directory / "bin/postgres").is_file():
        raise RuntimeError(f"Missing installed PostgreSQL server: {directory / 'bin/postgres'}")
    return {str(path.relative_to(directory)): runtime.digest(path)
            for path in sorted(directory.rglob("*")) if path.is_file()}


def verify_postgres_install(guest):
    directory = WORK / ("postgres-guest-build" if guest else "postgres-native-build")
    stamp = directory / "experiment-inputs.json"
    metadata = json.loads(stamp.read_text())
    if runtime.artifact_only():
        if metadata["configure"] != list(map(str, configure_args(guest)[1:])):
            raise RuntimeError("PostgreSQL compiler/configure settings do not match the artifact build")
    else:
        if any(metadata.get(key) != value for key, value in postgres_inputs(guest).items()):
            raise RuntimeError("PostgreSQL build inputs changed; rebuild before packaging")
    config = (directory / "src/include/pg_config.h").read_text()
    if re.search(r"^\s*#\s*define\s+USE_ASSERT_CHECKING\b", config, re.MULTILINE):
        raise RuntimeError("Comparison PostgreSQL builds must have assertions disabled")
    if metadata.get("version") != runtime.pins()["postgres"]["version"]:
        raise RuntimeError("PostgreSQL artifact version does not match the selected version")
    if metadata.get("pg_config_sha256") != runtime.digest(directory / "src/include/pg_config.h"):
        raise RuntimeError("PostgreSQL configuration header does not match the verified build")
    if metadata.get("installed_sha256") != installed_hashes(guest):
        raise RuntimeError("Installed PostgreSQL files do not match the verified build")
    installed = (DATA / "guest-install/usr/local/bin/postgres") if guest else NATIVE / "bin/postgres"
    if not runtime.artifact_only() and \
            runtime.digest(directory / "src/backend/postgres") != runtime.digest(installed):
        raise RuntimeError("Installed PostgreSQL does not match the verified build")
    return metadata


def build_settings(guest):
    verify_postgres_install(guest)
    directory = WORK / ("postgres-guest-build" if guest else "postgres-native-build")
    return {"configure": json.loads((directory / "experiment-inputs.json").read_text())["configure"],
            "assertions": False, "pg_config_sha256": runtime.digest(directory / "src/include/pg_config.h")}


def build_postgres(guest):
    runtime.require_source_build()
    jobs = f"-j{runtime.build_jobs()}"
    directory = WORK / ("postgres-guest-build" if guest else "postgres-native-build")
    directory.mkdir(exist_ok=True)
    args = configure_args(guest)
    config = directory / "config.status"
    expected = list(map(str, args[1:]))
    inputs = postgres_inputs(guest)
    stamp = directory / "experiment-inputs.json"
    # PostgreSQL's Makefiles do not track changes to configure/compiler flags.
    if config.exists():
        import shlex
        actual = shlex.split(runtime.run([config, "--config"], capture=True))
        previous = json.loads(stamp.read_text()) if stamp.exists() else {}
        changed = stamp.exists() and any(previous.get(key) != value for key, value in inputs.items())
        if actual != expected or changed or (guest and not stamp.exists()):
            runtime.run(["make", jobs, "clean"], cwd=directory)
            runtime.run(args, cwd=directory)
    else:
        runtime.run(args, cwd=directory)
    runtime.run(["make", jobs, "-C", "src/backend", "generated-headers"], cwd=directory)
    if guest:
        install = DATA / "guest-install"
        install.mkdir(exist_ok=True)
        for target in ("src/backend", "src/timezone", "src/pl/plpgsql"):
            runtime.run(["make", jobs, "-C", target, "all", "install",
                        f"DESTDIR={install}"], cwd=directory)
    else:
        runtime.run(["make", jobs], cwd=directory)
        runtime.run(["make", jobs, "install"], cwd=directory)
    runtime.write_json(stamp, dict(inputs, version=runtime.pins()["postgres"]["version"],
                                  pg_config_sha256=runtime.digest(directory / "src/include/pg_config.h"),
                                  installed_sha256=installed_hashes(guest)))


def bytes_in(path):
    def fail(error):
        raise error
    total = 0
    for directory, _, files in os.walk(path, onerror=fail, followlinks=False):
        for name in files:
            total += (Path(directory) / name).lstat().st_size
    return total


def inputs():
    paths = [HERE / "sources.toml", HERE / "runtime.py", HERE / "postgres.py", HERE / "Makefile",
             runtime.VERSION_DIR / "Makefile", runtime.VERSION_DIR / "sources.toml",
             HERE / "rootfs/init.c", HERE / "rootfs/kernel.conf", PROFILE,
             runtime.patch_directory("postgres") / "series"]
    paths.extend(runtime.patch_files("postgres"))
    for name in runtime.PATCH_TARGETS:
        paths.extend(runtime.patch_files(name))
        series = runtime.patch_directory(name) / "series"
        if series.exists():
            paths.append(series)
    return {str(path): runtime.digest(path) for path in paths}


def check_version(output):
    expected = f"postgres (PostgreSQL) {runtime.pins()['postgres']['version']}"
    if output.strip() != expected:
        raise RuntimeError(f"Unexpected native PostgreSQL version: {output.strip()}")


def ram_profile():
    profile = PROFILE.read_text()
    if int(runtime.pins()["postgres"]["version"].split(".")[0]) >= 18:
        profile += "\nio_method = sync\n"
    return profile


def verify_version_settings(session):
    if int(runtime.pins()["postgres"]["version"].split(".")[0]) >= 18:
        expect(session, "SELECT current_setting('io_method'),current_setting('data_checksums');",
               ["sync|on"])


def package():
    identity = runtime.guest_identity()
    if not runtime.artifact_only():
        prepare_sources()
    native_build = verify_postgres_install(False)
    guest_build = verify_postgres_install(True)
    kernel = json.loads((DATA / "kernel.json").read_text())
    runtime.verify_kernel_metadata(kernel)
    if kernel["kernel_sha256"] != runtime.digest(DATA / "kernel-build/elfloader_hyperlight-x86_64") or \
            kernel["cli_sha256"] != runtime.digest(DATA / "hluk") or \
            kernel.get("init_sha256") != runtime.digest(DATA / "pg-init"):
        raise RuntimeError("Guest kernel/CLI/init changed since its verified build")
    check_version(runtime.run([NATIVE / "bin/postgres", "--version"], capture=True))
    if ROOTFS.exists():
        if not (DATA / "build.json").exists():
            raise RuntimeError("Unrecognized/partial rootfs; preserve it or remove this specific "
                               "generated ram-postgres/rootfs directory before repackaging")
        shutil.rmtree(ROOTFS)
    ROOTFS.mkdir()
    for directory in ("usr/local/bin", "usr/local/lib/postgresql", "usr/local/share",
                      "lib", "etc", "tmp", "dev", "proc/self"):
        (ROOTFS / directory).mkdir(parents=True, exist_ok=True)
    installed = DATA / "guest-install/usr/local"
    shutil.copy2(installed / "bin/postgres", ROOTFS / "usr/local/bin/postgres")
    for directory in ("lib/postgresql", "share/postgresql"):
        shutil.copytree(installed / directory, ROOTFS / "usr/local" / directory,
                        dirs_exist_ok=True, symlinks=False,
                        ignore=shutil.ignore_patterns("pgxs", "*.a"))
    shutil.copy2(Path("/lib/ld-musl-x86_64.so.1").resolve(),
                 ROOTFS / "lib/ld-musl-x86_64.so.1")
    (ROOTFS / "proc/self/maps").symlink_to("/dev/maps")
    (ROOTFS / "etc/passwd").write_text(
        f"postgres:x:{identity['uid']}:{identity['gid']}:guest:/pgdata:/bin/false\n")
    (ROOTFS / "etc/group").write_text(f"postgres:x:{identity['gid']}:\n")
    (ROOTFS / "etc/ld-musl-x86_64.path").write_text("/lib:/usr/local/lib:/usr/local/lib/postgresql\n")
    shutil.copy2(DATA / "pg-init", ROOTFS / "pg-init")
    elf = runtime.run(["readelf", "-h", "-l", ROOTFS / "usr/local/bin/postgres"], capture=True)
    if "DYN (Position-Independent Executable file)" not in elf:
        raise RuntimeError("PostgreSQL guest must be PIE")
    if "/lib/ld-musl-x86_64.so.1" not in elf:
        raise RuntimeError("PostgreSQL guest must use packaged musl")
    password = DATA / "password"
    password.write_text(secrets.token_urlsafe(32) + "\n")
    password.chmod(0o600)
    runtime.run(["timeout", "--kill-after=5s", "60s", NATIVE / "bin/initdb",
                "-D", ROOTFS / "pgdata", "--username=postgres", "--encoding=UTF8",
                "--locale=C", "--auth-local=reject", "--auth-host=scram-sha-256",
                f"--pwfile={password}", "--no-sync"])
    with (ROOTFS / "pgdata/postgresql.conf").open("a") as config:
        config.write("\n" + ram_profile())
    (ROOTFS / "pgdata/pg_hba.conf").write_text(
        "host all all 127.0.0.1/32 scram-sha-256\n"
        "host all all 0.0.0.0/0 reject\n"
        "host all all ::0/0 reject\n")
    if (ROOTFS / "pgdata/postmaster.pid").exists() or \
            any((ROOTFS / "pgdata/pg_dynshmem").iterdir()):
        raise RuntimeError("Initial rootfs contains live/stale process or DSM state")
    if bytes_in(ROOTFS / "pgdata") > BUDGET or bytes_in(ROOTFS) > BUDGET:
        raise RuntimeError("Initial rootfs exceeds the 512 MiB experiment budget")
    names = sorted(str(p.relative_to(ROOTFS)) for p in ROOTFS.rglob("*"))
    with (DATA / "postgres.cpio").open("wb") as output:
        subprocess.run(["cpio", "-o", "-H", "newc", "--reproducible",
                        f"--owner={identity['uid']}:{identity['gid']}"],
                       cwd=ROOTFS, input=("\n".join(names) + "\n").encode(),
                       stdout=output, check=True)
    runtime.write_json(DATA / "build.json", {
        "version": runtime.pins()["postgres"]["version"],
        "inputs": inputs(),
        "archive_sha256": runtime.pins()["postgres"]["sha256"],
        "kernel_sha256": runtime.digest(DATA / "kernel-build/elfloader_hyperlight-x86_64"),
        "cli_sha256": runtime.digest(DATA / "hluk"),
        "guest_uid": identity["uid"],
        "guest_gid": identity["gid"],
        "kernel": json.loads((DATA / "kernel.json").read_text()),
        "postgres_guest_build": {key: guest_build[key] for key in ("configure", "source_tree", "patches")},
        "postgres_native_build": {key: native_build[key] for key in ("configure", "source_tree", "patches")},
        "native_initdb_sha256": runtime.digest(NATIVE / "bin/initdb"),
        "native_psql_sha256": runtime.digest(NATIVE / "bin/psql"),
        "postgres_sha256": runtime.digest(ROOTFS / "usr/local/bin/postgres"),
        "rootfs_sha256": runtime.digest(DATA / "postgres.cpio"),
        "profile_sha256": runtime.digest(PROFILE),
        "pgdata_bytes": bytes_in(ROOTFS / "pgdata"),
        "rootfs_bytes": bytes_in(ROOTFS),
        "patches": [{"name": p.name, "sha256": runtime.digest(p)}
                    for p in runtime.patch_files("postgres")],
        "profile": "RAM-only; fsync=off; no mounts or warm snapshots",
    })


class Session:
    def __init__(self, name, env, log_dir=DATA, port=PORT):
        self.log = (log_dir / f"psql-{name}.log").open("wb")
        self.process = subprocess.Popen(
            [str(NATIVE / "bin/psql"), "-X", "-qAt", "-F", "|",
             "-v", "ON_ERROR_STOP=1", "-h", "127.0.0.1", "-p", str(port),
             "-U", "postgres", "-d", "postgres"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log, env=env)
        self.buffer = b""
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.process.stdout, selectors.EVENT_READ)

    def execute(self, sql, timeout=10):
        marker = "HL_DONE_" + secrets.token_hex(8)
        self.process.stdin.write((sql + "\n\\echo " + marker + "\n").encode())
        self.process.stdin.flush()
        lines = []
        deadline = time.monotonic() + timeout
        while True:
            if b"\n" in self.buffer:
                line, self.buffer = self.buffer.split(b"\n", 1)
                value = line.decode().rstrip("\r")
                if value == marker:
                    return lines
                if value:
                    lines.append(value)
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self.selector.select(remaining):
                raise RuntimeError(f"SQL statement exceeded its {timeout}-second deadline")
            chunk = os.read(self.process.stdout.fileno(), 4096)
            if not chunk:
                raise RuntimeError(f"psql exited during SQL; inspect {self.log.name}")
            self.buffer += chunk
            if len(self.buffer) > 65536 or len(lines) > 1000:
                raise RuntimeError("SQL output exceeded the bounded test budget")

    def close(self):
        try:
            if self.process.poll() is None:
                self.process.stdin.write(b"\\q\n")
                self.process.stdin.flush()
            code = self.process.wait(timeout=10)
            if code != 0:
                raise RuntimeError(f"psql exited {code}; inspect {self.log.name}")
        finally:
            if self.process.poll() is None:
                self.process.kill()
                self.process.wait(timeout=5)
            self.release()

    def release(self):
        self.process.stdin.close()
        self.process.stdout.close()
        self.selector.close()
        self.log.close()

    def disconnect(self):
        """Intentionally drop this client, including an open transaction."""
        try:
            if self.process.poll() is None:
                self.process.kill()
            return self.process.wait(timeout=5)
        finally:
            self.release()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def expect(session, sql, expected):
    actual = session.execute(sql)
    if actual != expected:
        raise RuntimeError(f"SQL mismatch for {sql!r}: {actual!r}, expected {expected!r}")


def descendants(pid):
    found = []
    pending = [pid]
    while pending:
        parent = pending.pop()
        path = Path(f"/proc/{parent}/task/{parent}/children")
        try:
            children = list(map(int, path.read_text().split()))
        except FileNotFoundError:
            continue
        found.extend(children)
        pending.extend(children)
    return found


def cli_pid(process):
    for pid in descendants(process.pid):
        comm = Path(f"/proc/{pid}/comm")
        if comm.exists() and comm.read_text().strip() == "hluk":
            return pid
    raise RuntimeError("Cannot locate this test's running hluk process")


def rss_kib(pid):
    status = Path(f"/proc/{pid}/status").read_text()
    return int(next(line.split()[1] for line in status.splitlines()
                    if line.startswith("VmRSS:")))


def check_rss_growth(before, after, limit=32768):
    if after - before > limit:
        raise RuntimeError(f"Reconnect RSS growth {after - before} KiB exceeded {limit} KiB")


def stop_guest(process, identity):
    if process.poll() is None:
        try:
            with socket.create_connection(("127.0.0.1", CONTROL_PORT), timeout=2) as control:
                control.sendall((identity + "\n").encode())
            process.wait(timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            if process.poll() is not None:
                return process.returncode
            owned = descendants(process.pid)
            for pid in reversed(owned):
                killed = subprocess.run(["sudo", "-n", "kill", "-KILL", str(pid)],
                                        capture_output=True, text=True)
                if killed.returncode and Path(f"/proc/{pid}").exists():
                    raise RuntimeError(f"Cannot terminate owned process {pid}: {killed.stderr}")
                if killed.returncode:
                    print(f"Cleanup: owned process {pid} already exited", file=sys.stderr)
            if process.poll() is None:
                runtime.run(["sudo", "-n", "kill", "-KILL", process.pid])
            process.wait(timeout=5)
            raise RuntimeError("Guest failed its graceful shutdown deadline")
    return process.returncode


def validate_guest_output(output, code, uid):
    for case in ("shared-creator-exit", "guest-ownership", "postmaster-shutdown"):
        runtime.validate_result(case, output, code)
    if not re.search(rf"^PG_INIT postmaster=\d+ uid={uid}$", output, re.MULTILINE) or \
            "PG_INIT rejected invalid shutdown identity" not in output:
        raise RuntimeError("Non-root identity or control authentication was not observed")


def test():
    if not runtime.artifact_only():
        runtime.verify_upstream()
        runtime.prepare_patches()
        prepare_sources()
    metadata = json.loads((DATA / "build.json").read_text())
    if metadata["inputs"] != inputs():
        raise RuntimeError("RAM-backed guest inputs changed; rebuild/repackage before SQL tests")
    guest_identity = runtime.guest_identity()
    if {"uid": metadata.get("guest_uid"), "gid": metadata.get("guest_gid")} != guest_identity:
        raise RuntimeError("RAM-backed guest UID/GID changed; rebuild/repackage before SQL tests")
    for key, path in (("kernel_sha256", DATA / "kernel-build/elfloader_hyperlight-x86_64"),
                      ("cli_sha256", DATA / "hluk"),
                      ("rootfs_sha256", DATA / "postgres.cpio"),
                      ("native_initdb_sha256", NATIVE / "bin/initdb"),
                      ("native_psql_sha256", NATIVE / "bin/psql"),
                      ("profile_sha256", PROFILE)):
        if runtime.digest(path) != metadata[key]:
            raise RuntimeError(f"Changed artifact/input; rebuild before SQL tests: {path}")
    for port in (PORT, CONTROL_PORT):
        with socket.socket() as reservation:
            reservation.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            reservation.bind(("127.0.0.1", port))
    password = (DATA / "password").read_text().strip()
    pgpass = DATA / "pgpass"
    pgpass.write_text(f"127.0.0.1:{PORT}:postgres:postgres:{password}\n")
    pgpass.chmod(0o600)
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env.update(PGPASSFILE=str(pgpass), PGCONNECT_TIMEOUT="2", PGAPPNAME="ram-sql-client")
    identity = secrets.token_hex(16)
    command = ["timeout", "--kill-after=5s", "180s", DATA / "hluk",
               "run", "--cold", "--scratch-mb", "512",
               "--initrd", DATA / "postgres.cpio", "--entry", "/pg-init",
               "--port", str(PORT), "--port", str(CONTROL_PORT),
               "--env", f"HL_PG_VM_ID={identity}",
               "--env", "PATH=/usr/local/bin:/usr/bin:/bin"]
    if not (os.access("/dev/kvm", os.R_OK) and os.access("/dev/kvm", os.W_OK)):
        command = ["sudo", "-n", *command]
    result = {"status": "running", "profile": "RAM-only", "port": PORT,
              "max_rss_growth_kib": 32768}
    runtime.write_json(DATA / "results.json", result)
    with (DATA / "guest.log").open("wb") as log:
        print("+ launching one fresh RAM-only PostgreSQL guest", flush=True)
        process = subprocess.Popen(list(map(str, command)), cwd=WORK, stdin=subprocess.DEVNULL,
                                   stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            deadline = time.monotonic() + 30
            while True:
                if process.poll() is not None:
                    raise RuntimeError(f"Guest exited {process.returncode}; inspect {DATA / 'guest.log'}")
                ready = subprocess.run(
                    [str(NATIVE / "bin/pg_isready"), "-h", "127.0.0.1", "-p",
                     str(PORT), "-U", "postgres", "-d", "postgres", "-t", "1"],
                    env=env, capture_output=True, text=True, timeout=3)
                if ready.returncode == 0:
                    break
                if ready.returncode not in (1, 2):
                    raise RuntimeError(f"Readiness check failed: {ready.stderr}")
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"PostgreSQL readiness deadline; inspect {DATA / 'guest.log'}")
                time.sleep(0.1)
            host_pid = cli_pid(process)
            result["host_pid"] = host_pid
            with socket.create_connection(("127.0.0.1", CONTROL_PORT), timeout=2) as control:
                control.sendall(b"wrong-identity\n")
            wrong = DATA / "pgpass-wrong"
            wrong.write_text(f"127.0.0.1:{PORT}:postgres:postgres:wrong-password\n")
            wrong.chmod(0o600)
            rejected = subprocess.run(
                [str(NATIVE / "bin/psql"), "-X", "-h", "127.0.0.1", "-p", str(PORT),
                 "-U", "postgres", "-d", "postgres", "-c", "SELECT 1"],
                env=dict(env, PGPASSFILE=str(wrong)), capture_output=True, text=True, timeout=10)
            if rejected.returncode == 0 or "password authentication failed" not in rejected.stderr:
                raise RuntimeError("Wrong-password authentication was not rejected as expected")
            result["wrong_password_rejected"] = True
            with Session("a", env) as a, Session("b", env) as b:
                pids = [a.execute("SELECT pg_backend_pid();"),
                        b.execute("SELECT pg_backend_pid();")]
                if len(pids[0]) != 1 or len(pids[1]) != 1 or pids[0] == pids[1]:
                    raise RuntimeError(f"Expected distinct simultaneous backends: {pids}")
                result["backend_pids"] = [int(values[0]) for values in pids]
                expect(a, "SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend';", ["2"])
                workers = set(a.execute("SELECT backend_type FROM pg_stat_activity;"))
                if not {"checkpointer", "background writer", "walwriter"} <= workers:
                    raise RuntimeError(f"Required auxiliary processes missing: {workers}")
                result["auxiliary_processes"] = sorted(workers - {"client backend"})
                verify_version_settings(a)
                expect(a, "SHOW fsync;", ["off"])
                major, minor = map(int, runtime.pins()["postgres"]["version"].split("."))
                expect(a, "SHOW server_version_num;", [str(major * 10000 + minor)])
                expect(a, "SELECT current_user;", ["postgres"])
                expect(a, "SHOW max_connections;", ["2"])
                expect(a, "SHOW max_stack_depth;", ["512kB"])
                a.execute("CREATE TABLE gate (id int PRIMARY KEY, value text);")
                a.execute("BEGIN; INSERT INTO gate VALUES (1, 'committed');")
                expect(b, "SELECT count(*) FROM gate;", ["0"])
                a.execute("COMMIT;")
                expect(b, "SELECT id, value FROM gate ORDER BY id;", ["1|committed"])
                a.execute("BEGIN; INSERT INTO gate VALUES (2, 'rolled-back'); ROLLBACK;")
                expect(b, "SELECT count(*) FROM gate;", ["1"])
                b.execute("BEGIN; UPDATE gate SET value='temporary'; ROLLBACK;")
                expect(a, "SELECT value FROM gate;", ["committed"])
                b.execute("BEGIN; UPDATE gate SET value='from-b'; COMMIT;")
                expect(a, "SELECT value FROM gate;", ["from-b"])
                b.execute("UPDATE gate SET value='committed';")
                a.execute("SET application_name='ram_session_a'; SET timezone='UTC';"
                          "CREATE TEMP TABLE isolated (v int); INSERT INTO isolated VALUES (11);")
                b.execute("SET application_name='ram_session_b'; SET timezone='GMT';"
                          "CREATE TEMP TABLE isolated (v int); INSERT INTO isolated VALUES (22);")
                expect(a, "SELECT current_setting('application_name'),current_setting('timezone'),v FROM isolated;",
                       ["ram_session_a|UTC|11"])
                expect(b, "SELECT current_setting('application_name'),current_setting('timezone'),v FROM isolated;",
                       ["ram_session_b|GMT|22"])
                result["transactions_and_session_isolation"] = True
                size = a.execute("SELECT (SELECT sum(pg_database_size(oid)) FROM pg_database)"
                                 " + (SELECT sum(size) FROM pg_ls_waldir());")
                if len(size) != 1 or int(size[0]) > BUDGET:
                    raise RuntimeError(f"Live database/WAL budget exceeded: {size}")
                result["database_and_wal_bytes"] = int(size[0])
            for i in range(4):
                with Session(f"warmup-{i}", env) as session:
                    expect(session, "SELECT count(*) FROM gate;", ["1"])
            baseline_rss = rss_kib(host_pid)
            for i in range(24):
                with Session(f"reconnect-{i}", env) as session:
                    expect(session, "SELECT current_setting('application_name');", ["ram-sql-client"])
                    expect(session, "SELECT to_regclass('pg_temp.isolated') IS NULL;", ["t"])
                    expect(session, "SELECT count(*) FROM gate;", ["1"])
            final_rss = rss_kib(host_pid)
            result.update(reconnections=24, warmup_connections=4,
                          rss_before_kib=baseline_rss, rss_after_kib=final_rss)
            check_rss_growth(baseline_rss, final_rss, result["max_rss_growth_kib"])
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            result.update(status="failed", error=str(error))
            raise
        finally:
            try:
                result["guest_exit"] = stop_guest(process, identity)
            finally:
                runtime.write_json(DATA / "results.json", result)
    output = (DATA / "guest.log").read_text()
    try:
        validate_guest_output(output, result["guest_exit"], metadata["guest_uid"])
    except RuntimeError as error:
        result.update(status="failed", error=str(error))
        runtime.write_json(DATA / "results.json", result)
        raise
    result["status"] = "passed"
    runtime.write_json(DATA / "results.json", result)
    print("PASS sql: two sessions, transactions, isolation, 24 reconnects, clean shutdown")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "kernel", "build-native", "build-guest", "package", "test"))
    command = parser.parse_args().command
    DATA.mkdir(parents=True, exist_ok=True)
    with runtime.upstream_lock(), (WORK / "runtime.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if command == "prepare":
            prepare_sources()
        elif command == "kernel":
            runtime.build(overlay=HERE / "rootfs/kernel.conf", output=DATA)
        elif command.startswith("build-"):
            prepare_sources()
            build_postgres(command == "build-guest")
        elif command == "package":
            package()
        else:
            test()


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, subprocess.CalledProcessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
