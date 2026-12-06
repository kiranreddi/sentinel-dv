# Production Deployment

Sentinel DV is an MCP server that runs locally over **stdio** (MCP clients such as Claude Desktop or other registry-aware hosts). It is not a web HTTP service and is **not** deployed to Vercel or similar serverless hosts.

For “always on” deployments, you can run it under `systemd`.

## Server unit (example)

Create `/etc/systemd/system/sentinel-dv.service`:

```ini
[Unit]
Description=Sentinel DV MCP server
After=network.target

[Service]
Type=simple
WorkingDirectory=/path/to/sentinel-dv
Environment=PYTHONUNBUFFERED=1
Environment=SENTINEL_DV_CONFIG=/path/to/config.yaml

ExecStart=/usr/bin/python3 -m sentinel_dv.server

Restart=on-failure

[Install]
WantedBy=multi-user.target
```

## Indexing

Rebuilds are atomic. `sentinel-dv-index` parses artifacts into a temporary
DuckDB file and replaces the published index only after that build succeeds.
A malformed report leaves the previous index in place.

Open MCP sessions keep a read-only connection. The next tool call reopens the
index when the published file changes, so clients do not need a process
restart to see a successful rebuild. If a rebuild reports that a DuckDB
write-ahead log is still present, close the process that was writing the
index and run the indexer again.

`python -m sentinel_dv.indexing.indexer` without `--index-all` does not build
an index. Use the console script:

```bash
sentinel-dv-index --config /path/to/config.yaml --index-all
```

`runs.list` orders runs by report time when the artifact has one, otherwise
by file modification time. Those fallback rows set `chronology_uncertain` to
true. `index_built_at` is the time the snapshot was published and is not used
as the regression time. Seeded attempts stay separate: a failing seed and a
passing seed of the same test are two rows, and the failure points at the
failing attempt.

