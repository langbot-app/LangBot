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

## Cold handoff and full-tree verification

The cold-recovery job starts a private PostgreSQL metadata service and MinIO object store. The publishing client unmounts, and its cache is removed. Each reader starts with a new mount and cache. After the first verified LocalAgent result, the probe walks every fixture entry, hashes every regular file and compares the paths, contents, executable flags, symlink targets and empty directories with an independently computed source digest.

Each trial records these two completion times (`first_result_ms`, `full_result_ms`). The JuiceFS rows also read its object GET payload counter at both boundaries. The sparse-read correctness check requires nonzero object reads and fewer bytes fetched at first use than the fixture's logical size. For the packed control the byte count is the downloaded compressed object's length. These quantities exclude protocol framing, metadata traffic and disk reads. Timings are reported as samples without a threshold on shared runners.

The **Box cold workspace recovery** workflow runs on changes to this probe. Its PR job uses the plugin fixture; scheduled and manual runs include the tracked checkout. Both use the same locked environment to assemble the fixture. The resulting JSON and list of installed distributions are uploaded as Actions artifacts. Local Linux acceptance also uses the optional nsjail check.

```sh
uv sync --dev --frozen
.venv/bin/python scripts/probes/box_workspace_fixture.py "$fixture_path" --with-checkout
PYTHONPATH=sdk/src .venv/bin/python scripts/probes/box_lazy_workspace.py \
  --fixture "$fixture_path" --work-dir "$scratch" --juicefs "$JUICEFS" \
  --minio-image "$MINIO_IMAGE" --postgres-image "$POSTGRES_IMAGE" --rounds 3 > cold.json
```

Use a new fixture path, an existing scratch directory and locally available container images. PostgreSQL separates reader metadata access from the writer's local files. This setup still shares a physical host, object-store cache and operating-system cache across clients. Its full-tree measurement follows the sparse read and includes the time already spent producing that result.
