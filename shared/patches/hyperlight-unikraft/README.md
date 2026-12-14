# Host filesystem patch

Base: Hyperlight-Unikraft `84477315159eee670e576ed40a028ea9bf7b9253`.
Locally authored for the persistent storage backend; not submitted upstream. The affected Apache-2.0
copyright/license notices remain in the pinned source.

[series](series) adds:

- Explicit `FsBackend::sync`, with an unsupported/error default, never a
  successful no-op. The directory backend invokes the opened OS file's
  `sync_all` or `sync_data`; directory synchronization uses `sync_all`.
- `fs_sync(mount, path, data_only)` and `fs_list_page` registered through
  the runtime's immediate, first-poll and batched dispatch, with errno propagation.
- Actual Unix uid/gid appended to stat replies. Constructors retain uid/gid 0
  for existing non-directory backends.
- Bounded `fs_list_page` replies, in lexical cursor order. The directory
  backend retains only a page of entries, propagates enumeration errors, and
  refuses undecodable names instead of skipping them.
- Public capability-confined `DirBackend::open` for the experiment's observed
  and quota-limited wrapper. All operations remain beneath its directory.
- `FsBackend::immediate` defaults to false. The storage host opts in because
  it wraps synchronous directory operations in ready `FsFuture`s, keeping
  quota accounting and auditing inline without parking under guest vnode locks.
- Snapshot-contract version 16. No sample profile restores snapshots.

The host registers both `fs_list` and `fs_list_page`. The guest kernel
requires the matching stat fields and host functions; build both together
with the [Unikraft patch](../unikraft/README.md). The 62-byte `fs_stat`
reply does not fit the unpatched kernel's 54-byte buffer.
Pages are stable while a directory is unchanged. Modifying a directory
during enumeration is not a snapshot of that directory.

Tests: directory backend sync and confinement, 5,000-entry bounded pagination,
error/quota forwarding, actual KVM file/directory sync error probes, and the
PostgreSQL fsync-on storage gate.
