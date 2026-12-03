#!/usr/bin/env python3
"""Persistent PostgreSQL demos and observed storage-boundary validation."""

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import time

import runtime
import postgres

HERE = runtime.HERE
WORK = runtime.WORK
DATA = WORK / "persistent-postgres"
STORAGE = DATA / "storage"
ROOTFS = DATA / "rootfs"
PROFILE = HERE / "rootfs/persistent.conf"


@contextmanager
def ownership(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError(f"storage is already owned by another experiment: {path}") from error
        yield fd
    finally:
        os.close(fd)


def crate_files():
    return [HERE.parent / "Cargo.toml", HERE.parent / "Cargo.lock",
            HERE.parent / "rust-toolchain.toml",
            HERE / "storage-host/Cargo.toml", HERE / "storage-host/src/main.rs"]


def inputs():
    paths = [HERE / "sources.toml", HERE / "runtime.py", HERE / "postgres.py", HERE / "storage.py",
             HERE / "Makefile", *crate_files(),
             runtime.VERSION_DIR / "Makefile", runtime.VERSION_DIR / "sources.toml",
             HERE / "tests/storage.c", HERE / "rootfs/init.c", HERE / "rootfs/kernel.conf", PROFILE]
    for name in (*runtime.PATCH_TARGETS, "postgres"):
        paths.extend(runtime.patch_files(name))
        series = runtime.patch_directory(name) / "series"
        if series.exists():
            paths.append(series)
    return {str(path): runtime.digest(path) for path in paths}


def host_inputs():
    paths = [HERE / "storage.py", *crate_files(),
             HERE / "tests/storage.c", HERE / "rootfs/kernel.conf"]
    return {"runtime": runtime.build_inputs(),
            "files": {str(path): runtime.digest(path) for path in paths}}


def build():
    runtime.require_source_build()
    runtime.verify_rust_dependencies(HERE.parent / "Cargo.lock")
    runtime.build(HERE / "rootfs/kernel.conf", DATA)
    env = runtime.cargo_env()
    workspace = ["--manifest-path", HERE.parent / "Cargo.toml", "--package", "storage-host"]
    runtime.run(["cargo", "build", "--release", "--locked", *workspace],
               cwd=runtime.UPSTREAM, env=env)
    shutil.copy2(WORK / "cargo/release/storage-host", DATA / "storage-host")
    runtime.run(["cargo", "test", "--release", "--locked", "--lib", "hostfs::tests"],
                cwd=runtime.UPSTREAM, env=env)
    runtime.run(["cargo", "test", "--release", "--locked", *workspace],
                cwd=runtime.UPSTREAM, env=env)
    runtime.compile_guest_executable(HERE / "tests/storage.c", DATA / "storage-probe")
    runtime.write_json(DATA / "host.json", {
        "inputs": host_inputs(), "rust_build": runtime.RUST_BUILD,
        "guest_identity": runtime.guest_identity(),
        "host_sha256": runtime.digest(DATA / "storage-host"),
        "kernel_sha256": runtime.digest(DATA / "kernel-build/elfloader_hyperlight-x86_64"),
        "init_sha256": runtime.digest(DATA / "pg-init"),
        "probe_sha256": runtime.digest(DATA / "storage-probe"),
    })


def verify_host_artifacts():
    host = json.loads((DATA / "host.json").read_text())
    if not runtime.artifact_only() and host["inputs"] != host_inputs():
        raise RuntimeError("storage build inputs changed; run storage-build")
    if host.get("rust_build") != runtime.RUST_BUILD:
        raise RuntimeError("Storage host must use the verified release build; run storage-build")
    identity = runtime.guest_identity()
    if host.get("guest_identity") != identity:
        raise RuntimeError("Storage host UID/GID changed; run storage-build")
    kernel = json.loads((DATA / "kernel.json").read_text())
    runtime.verify_kernel_metadata(kernel)
    if host["kernel_sha256"] != kernel["kernel_sha256"] or \
            host["init_sha256"] != kernel["init_sha256"]:
        raise RuntimeError("Storage host and kernel metadata disagree; run storage-build")
    for field, path in (("host_sha256", DATA / "storage-host"),
                        ("kernel_sha256", DATA / "kernel-build/elfloader_hyperlight-x86_64"),
                        ("init_sha256", DATA / "pg-init"), ("probe_sha256", DATA / "storage-probe")):
        if host.get(field) != runtime.digest(path):
            raise RuntimeError(f"Storage guest tool changed; run storage-build: {path}")
    return host


def package():
    host = verify_host_artifacts()
    identity = runtime.guest_identity()
    if not runtime.artifact_only():
        postgres.prepare_sources()
    postgres.verify_postgres_install(False)
    postgres.verify_postgres_install(True)
    if ROOTFS.exists():
        if not (DATA / "build.json").exists():
            raise RuntimeError("unknown partial persistent rootfs; inspect before cleanup")
        shutil.rmtree(ROOTFS)
    ROOTFS.mkdir()
    for directory in ("usr/local/bin", "usr/local/lib/postgresql", "usr/local/share",
                      "lib", "etc", "tmp", "dev", "proc/self", "storage", "readonly"):
        (ROOTFS / directory).mkdir(parents=True, exist_ok=True)
    installed = postgres.DATA / "guest-install/usr/local"
    shutil.copy2(installed / "bin/postgres", ROOTFS / "usr/local/bin/postgres")
    for directory in ("lib/postgresql", "share/postgresql"):
        shutil.copytree(installed / directory, ROOTFS / "usr/local" / directory,
                        dirs_exist_ok=True, symlinks=False,
                        ignore=shutil.ignore_patterns("pgxs", "*.a"))
    shutil.copy2(Path("/lib/ld-musl-x86_64.so.1").resolve(), ROOTFS / "lib/ld-musl-x86_64.so.1")
    (ROOTFS / "proc/self/maps").symlink_to("/dev/maps")
    (ROOTFS / "etc/ld-musl-x86_64.path").write_text("/lib:/usr/local/lib:/usr/local/lib/postgresql\n")
    shutil.copy2(DATA / "pg-init", ROOTFS / "pg-init")
    shutil.copy2(DATA / "storage-probe", ROOTFS / "storage-probe")
    names = sorted(str(path.relative_to(ROOTFS)) for path in ROOTFS.rglob("*"))
    with (DATA / "postgres.cpio").open("wb") as archive:
        subprocess.run(["cpio", "-o", "-H", "newc", "--reproducible",
                        f"--owner={identity['uid']}:{identity['gid']}"],
                       cwd=ROOTFS, input=("\n".join(names) + "\n").encode(),
                       stdout=archive, check=True)
    runtime.write_json(DATA / "build.json", {
        "inputs": inputs(), "rust_build": host["rust_build"], "host_sha256": host["host_sha256"],
        "guest_identity": identity,
        "kernel_sha256": host["kernel_sha256"],
        "rootfs_sha256": runtime.digest(DATA / "postgres.cpio"),
        "postgres_sha256": runtime.digest(ROOTFS / "usr/local/bin/postgres"),
    })


def initialize():
    if STORAGE.exists():
        raise RuntimeError("persistent storage already exists; never overwrite PGDATA")
    STORAGE.mkdir(mode=0o700)
    with ownership(STORAGE):
        password = DATA / "password"
        password.write_text(secrets.token_urlsafe(32) + "\n")
        password.chmod(0o600)
        postgres.check_version(runtime.run([postgres.NATIVE / "bin/postgres", "--version"], capture=True))
        runtime.run(["timeout", "--kill-after=5s", "60s", postgres.NATIVE / "bin/initdb",
                    "-D", STORAGE / "pgdata", "--username=postgres", "--encoding=UTF8",
                    "--locale=C", "--auth-local=reject", "--auth-host=scram-sha-256",
                    f"--pwfile={password}"])
        with (STORAGE / "pgdata/postgresql.conf").open("a") as config:
            config.write("\n" + postgres.ram_profile() + "\n" + PROFILE.read_text())
        (STORAGE / "pgdata/pg_hba.conf").write_text(
            "host all all 127.0.0.1/32 scram-sha-256\nhost all all 0.0.0.0/0 reject\nhost all all ::0/0 reject\n")
        probes = STORAGE / "probes"
        (probes / "many").mkdir(parents=True)
        (probes / "fail-dir-sync").mkdir()
        for i in range(5000):
            (probes / "many" / f"entry-{i:04}").touch()
        runtime.write_json(DATA / "storage.json", {"initialized": True, "budget": postgres.BUDGET})
        write_storage_config()


def write_storage_config():
    if (STORAGE / "pgdata/postmaster.pid").exists():
        raise RuntimeError("cannot reconfigure a live or stale PostgreSQL data directory")
    config = STORAGE / "pgdata/postgresql.conf"
    marker = "\n# --- hlps persistent PostgreSQL managed profile ---\n"
    existing = config.read_text().split(marker, 1)[0]
    config.write_text(existing + marker + postgres.ram_profile()
                      + "\n" + PROFILE.read_text())
    meta = json.loads((DATA / "storage.json").read_text())
    meta.update(config_sha256=runtime.digest(config),
                profile_sha256=runtime.digest(PROFILE),
                hba_sha256=runtime.digest(STORAGE / "pgdata/pg_hba.conf"))
    runtime.write_json(DATA / "storage.json", meta)


def configure():
    with ownership(STORAGE):
        write_storage_config()


def command(entry, audit, identity, cpu=None):
    args = ["timeout", "--kill-after=5s", "120s", DATA / "storage-host",
            DATA / "postgres.cpio", STORAGE, audit, entry, identity]
    if cpu is not None:
        args = ["taskset", "--cpu-list", str(cpu), *args]
    if not (os.access("/dev/kvm", os.R_OK) and os.access("/dev/kvm", os.W_OK)):
        if not shutil.which("setpriv"):
            raise RuntimeError("setpriv is required to drop root before the persistent VM host")
        args = ["sudo", "-n", "setpriv", f"--reuid={os.getuid()}", f"--regid={os.getgid()}",
                f"--groups={os.stat('/dev/kvm').st_gid}", *args]
    return list(map(str, args))


def verify():
    if not runtime.artifact_only():
        runtime.verify_upstream()
        runtime.prepare_patches()
        postgres.prepare_sources()
    meta = json.loads((DATA / "build.json").read_text())
    if meta["inputs"] != inputs():
        raise RuntimeError("Storage build inputs changed; rebuild/repackage")
    if meta.get("rust_build") != runtime.RUST_BUILD:
        raise RuntimeError("Storage host must use the verified release build; rebuild/repackage")
    if meta.get("guest_identity") != runtime.guest_identity():
        raise RuntimeError("Storage guest UID/GID changed; rebuild/repackage")
    verify_host_artifacts()
    for field, path in (("host_sha256", DATA / "storage-host"),
                        ("kernel_sha256", DATA / "kernel-build/elfloader_hyperlight-x86_64"),
                        ("rootfs_sha256", DATA / "postgres.cpio"),
                        ("postgres_sha256", ROOTFS / "usr/local/bin/postgres")):
        if meta[field] != runtime.digest(path):
            raise RuntimeError(f"unverified storage artifact: {path}")


def audit_rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def validate_audit(rows, postgres):
    def observed(operation, path, ok):
        return any(row["operation"] == operation and row["path"] == path
                   and row["ok"] == ok for row in rows)
    if postgres:
        if not any(row["operation"] == "sync_all" and row["ok"] and
                   row["path"].startswith("pgdata/pg_wal/") for row in rows):
            raise RuntimeError("PostgreSQL WAL synchronization not observed")
        if not observed("sync_all", "pgdata/pg_logical", True):
            raise RuntimeError("PostgreSQL subdirectory synchronization not observed")
    else:
        for operation, path, ok in (
                ("sync_all", "probes", True),
                ("sync_all", "probes/sync-write", True),
                ("sync_all", "probes/dsync-write", True),
                ("sync_all", "probes/fail-sync", False),
                ("sync_all", "probes/fail-dir-sync", False),
                ("write", "probes/partial-write", False),
                ("write", "probes/quota", False)):
            if not observed(operation, path, ok):
                raise RuntimeError(f"missing storage-boundary evidence: {operation} {path} {ok}")
        pages = [r for r in rows if r["operation"] == "list_page" and r["path"] == "probes/many"]
        if len(pages) < 40 or not all(r["ok"] for r in pages):
            raise RuntimeError("large-directory pagination not observed")


def sql_test():
    for port in (postgres.PORT, postgres.CONTROL_PORT):
        with socket.socket() as reservation:
            reservation.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            reservation.bind(("127.0.0.1", port))
    audit = DATA / f"postgres-audit-{secrets.token_hex(4)}.jsonl"
    identity = secrets.token_hex(16)
    pgpass = DATA / "pgpass"
    pgpass.write_text(f"127.0.0.1:{postgres.PORT}:postgres:postgres:{(DATA / 'password').read_text().strip()}\n")
    pgpass.chmod(0o600)
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env.update(PGPASSFILE=str(pgpass), PGCONNECT_TIMEOUT="2", PGAPPNAME="persistent-postgres")
    with (DATA / "guest.log").open("wb") as log:
        process = subprocess.Popen(command("/pg-init", audit, identity), cwd=WORK,
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 30
            while True:
                if process.poll() is not None:
                    raise RuntimeError(f"PostgreSQL guest exited {process.returncode}; inspect {DATA / 'guest.log'}")
                ready = subprocess.run([str(postgres.NATIVE / "bin/pg_isready"), "-h", "127.0.0.1",
                                        "-p", str(postgres.PORT), "-U", "postgres", "-d", "postgres", "-t", "1"],
                                       env=env, capture_output=True, timeout=3)
                if ready.returncode == 0:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("persistent PostgreSQL startup deadline exceeded")
                time.sleep(0.1)
            denied = subprocess.run([sys.executable, str(HERE / "storage.py"), "lock-probe"],
                                    capture_output=True, text=True, timeout=5)
            if denied.returncode == 0 or "already owned" not in denied.stderr:
                raise RuntimeError("the running VM host did not retain exclusive storage ownership")
            competing_audit = DATA / f"competing-audit-{secrets.token_hex(4)}.jsonl"
            competing = subprocess.run(command("/storage-probe", competing_audit, secrets.token_hex(16)),
                                       capture_output=True, text=True, timeout=5)
            if competing.returncode == 0 or competing_audit.exists() or \
                    not any(word in competing.stderr.lower() for word in ("wouldblock", "would block")):
                raise RuntimeError("a competing VM host was not rejected before opening storage")
            with postgres.Session("storage", env, DATA) as session:
                postgres.verify_version_settings(session)
                for name, value in (("fsync", "on"), ("synchronous_commit", "on"), ("wal_sync_method", "fsync")):
                    postgres.expect(session, f"SHOW {name};", [value])
                session.execute("DROP TABLE IF EXISTS storage_gate; CREATE TABLE storage_gate(id int primary key);"
                                "BEGIN; INSERT INTO storage_gate VALUES (42); COMMIT; CHECKPOINT;")
                postgres.expect(session, "SELECT id FROM storage_gate;", ["42"])
                postgres.expect(session, "SELECT count(*) FROM pg_stat_activity WHERE backend_type IN "
                              "('checkpointer','background writer','walwriter');", ["3"])
        finally:
            code = postgres.stop_guest(process, identity)
    output = (DATA / "guest.log").read_text()
    runtime.validate_result("postmaster-shutdown", output, code)
    if (STORAGE / "pgdata/postmaster.pid").exists():
        raise RuntimeError("postmaster lockfile left after clean shutdown")
    rows = audit_rows(audit)
    validate_audit(rows, True)
    if postgres.bytes_in(STORAGE) > postgres.BUDGET:
        raise RuntimeError("live storage budget exceeded")
    return {"audit": str(audit), "successful_syncs": sum(r["operation"].startswith("sync") and r["ok"] for r in rows),
            "storage_bytes": postgres.bytes_in(STORAGE), "guest_exit": code}


def test():
    verify()
    storage_meta = json.loads((DATA / "storage.json").read_text())
    if not storage_meta["initialized"]:
        raise RuntimeError("storage initialization is incomplete")
    for field, path in (("config_sha256", STORAGE / "pgdata/postgresql.conf"),
                        ("hba_sha256", STORAGE / "pgdata/pg_hba.conf"),
                        ("profile_sha256", PROFILE)):
        if storage_meta.get(field) != runtime.digest(path):
            raise RuntimeError("persistent configuration changed; use storage-config explicitly")
    result = {"status": "running"}
    runtime.write_json(DATA / "results.json", result)
    with ownership(STORAGE):
        for name in ("io", "renamed", "sync-write", "dsync-write", "fail-sync",
                     "partial-write", "quota", "mode-dir"):
            path = STORAGE / "probes" / name
            if path.is_dir():
                path.rmdir()
            elif path.exists():
                path.unlink()
    # The host independently locks the directory before opening the backend.
    try:
        audit = DATA / f"probe-audit-{secrets.token_hex(4)}.jsonl"
        completed = subprocess.run(command("/storage-probe", audit, secrets.token_hex(16)),
                                   cwd=WORK, capture_output=True, text=True, timeout=130)
        (DATA / "probes.log").write_text(completed.stdout + completed.stderr)
        print(completed.stdout, end="")
        runtime.validate_result("storage", completed.stdout, completed.returncode)
        validate_audit(audit_rows(audit), False)
        result["probe_audit"] = str(audit)
        result["postgres"] = sql_test()
        result["second_writer_rejected"] = True
        result["status"] = "passed"
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        result.update(status="failed", error=str(error))
        raise
    finally:
        runtime.write_json(DATA / "results.json", result)
    print("PASS persistent-sql: observed syncs/errors, paginated directory, single writer, host-backed PostgreSQL")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("build", "package", "init", "configure", "test", "lock-probe"))
    args = parser.parse_args()
    DATA.mkdir(parents=True, exist_ok=True)
    if args.command == "lock-probe":
        with ownership(STORAGE):
            print("storage ownership acquired")
        return
    with runtime.upstream_lock(), (WORK / "runtime.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        {"build": build, "package": package, "init": initialize,
         "configure": configure, "test": test}[args.command]()


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
