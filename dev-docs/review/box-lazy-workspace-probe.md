# Sparse first use of a JuiceFS workspace

A cold JuiceFS client reached the first correct LocalAgent result in about 1.1 seconds in both fixtures on this Linux host. Eagerly fetching one compressed archive took about 2.0 and 5.4 seconds respectively, including verification, extraction and execution. For a large workspace with a sparse first operation, a host-side mount merits a deployment trial.

| Fixture | Regular files | File bytes | Packed object | Runs per mode | Fetch and extract archive | Cold JuiceFS | Copy whole tree through cold JuiceFS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| LocalAgent + in-tree SDK and installed dependencies | 3,240 | 66,537,398 | 20,929,995 bytes | 4 | 2.031 s | 1.062 s | 12.171 s |
| Same fixture plus the tracked LangBot checkout | 10,121 | 213,802,077 | 110,061,981 bytes | 2 | 5.363 s | 1.141 s | 38.023 s |

Times are sample medians from request to subprocess completion. Each mode produces the same checked value by running LocalAgent model selection and constructing an SDK message from the workspace dependencies. Mount time alone excludes the lazy client's import reads. The archive baseline is a single compressed snapshot fetched from MinIO, verified by SHA-256 and extracted to an empty directory. The copy-through-FUSE baseline measures the extra cost of fetching every path. Neither eager timing measures LangBot's candidate checkpoint implementation.

**Correctness.** After changing and renaming a file and deleting another, each FUSE trial unmounted and mounted again with a fresh client cache. The new view contained the expected bytes, relative symlink and empty directory, and the deletion persisted. An additional real SDK nsjail process read the plugin manifest through its mounted `/workspace`, wrote a checksum and exited. An independent mount read the checksum back. The jail used its existing isolation settings without the FUSE device or S3 credentials.

**Scope.** Base `69552f23`, Linux x86-64, Python 3.14.10, JuiceFS CE 1.4.2, one SQLite metadata database and a disposable MinIO service bound to loopback. The same host served objects for all clients. Every mount used a distinct client cache; host, OS and S3 caches remained warm. The measured plugin task ran in an isolated Python interpreter; the separate nsjail check exercised filesystem access. The samples cover sparse reads and graceful flush/remount. Cross-host failover, distributed metadata, full dependency builds, sustained writes, multiple tenants, quota accounting and interrupted writeback require separate evaluation before exposing a production provider.

## Reproduce

Use a disposable filesystem on Linux with a working unprivileged JuiceFS mount, Python 3.12+ and boto3. Supply an existing MinIO container image and a fixture built for the same Python interpreter as the probe. The tested small fixture contained the tracked LocalAgent package, in-tree SDK and the 56 installed distributions in its runtime dependency closure; the larger fixture also contained the tracked checkout. Package versions will affect timings and sizes.

```sh
fixture=$(mktemp -d)
scratch=$(mktemp -d)
cp -a plugins/Runner/LocalAgent "$fixture/"
uv pip install --python "$VIRTUAL_ENV/bin/python" --target "$fixture/deps" ./sdk
PYTHONPATH=sdk/src python scripts/probes/box_lazy_workspace.py \
  --fixture "$fixture" --work-dir "$scratch" --juicefs "$JUICEFS" \
  --minio-image "$MINIO_IMAGE" --rounds 4 --check-nsjail \
  --cgroup-v1-parent "${LANGBOT_NSJAIL_CGROUP_V1_PARENT:-}" > results.json
```

The script prints every sample and creates its own object-store container. Use a pre-authorized cgroup parent on cgroup v1 hosts. Omitting `--check-nsjail` runs the storage comparison alone.
