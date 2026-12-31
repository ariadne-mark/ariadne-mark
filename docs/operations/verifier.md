# Operate the verifier and recovery registry

The current kit provides a minimized public UI/API, isolated inference, signed
reports and a read-only registry. It has no provider content-signing key. Its
HTTP parent uses a separate Ed25519 report key, never passed to the media child;
the TLS edge has its own key. Use the [complete kit](deployment-kit.md) for the
reference deployment or [quickstart](verifier-quickstart.md) for standalone setup.

**C2PA scope.** C2PA lists [Ariadne Mark Exporter](https://spec.c2pa.org/conformance-explorer/?recordId=01a21232-8d40-724e-8971-864afc53fc42) as a conforming Generator Product (Max Assurance Level 1) and [Ariadne Mark Verifier](https://spec.c2pa.org/conformance-explorer/?recordId=01a21221-25a1-708e-a58e-843b88b5a4d0) as a conforming Validator Product. Both records cover Griffonix Inc.’s assessed products. A self-hosted verifier has its own configuration and does not inherit the listing. Check the signature, file binding and signer trust for each file.

## Standalone production configuration

After supplying actual files and a real public origin, the command shape is:

```sh
ariadne serve --host 127.0.0.1 --port 8080 --production   --trust-anchors issuer-roots.pem --registry state/assets.sqlite3   --public-sources reviewed-public-sources.json   --report-key private/verifier-report/report.key   --verifier-id https://YOUR-REAL-VERIFIER-HOST   --feedback-db state/feedback.sqlite
```

Replace the uppercase hostname and files with your actual configuration. For a
private TSA, add `--tsa-trust-anchors tsa-roots.pem` separately; manifest roots
do not become TSA roots. Built-in native TSA trust remains in use. Production
startup requires appropriate non-development roots and a report signer. A local
root does not establish public C2PA trust-list enrollment or truth of claims.
Place a buffering/rate-limiting TLS proxy in front; defaults bind to localhost.

## Evidence and privacy

`POST /verify?format=png|jpg|jpeg|mp4` accepts a raw binary upload. Local output
is minimized using reviewed public provider/system/version fields. The public
source allowlist is not a PII classifier. Invalid, incomplete, recovered and
trusted/untrusted evidence remain separate. Do not turn missing evidence into
a human-origin or authenticity verdict. See [result reference](../reference/api-cli.md).

Use [signed report verification](signed-reports.md) with a separately pinned
public key and submitted asset. Signed negatives/incomplete results remain
negative/incomplete. Full manifest publication is off by default and needs
explicit per-record review/opt-in; see [recovery API](c2pa-recovery.md).

Each internal failure writes one JSON line to stderr: time, HTTP status, stage
(`upload`, `queue`, `inference`, `worker_start`, `worker_channel`, `worker`, `report`,
`registry` or `feedback`), exception class, duration and the worker's exit status
when it ended by itself (`-9` usually means the memory limit). The kit edge logs
its 5xx answers with time, status and duration. Neither log holds addresses,
file names, IDs, URLs or exception messages. Read both with `docker compose logs`.
A line with status 200 and stage `registry` means that a check was answered
without registry recovery; its error is `registry_busy` or `registry_error`.

Uploads are temporary and removed on success/failure. Anonymous feedback stores
fixed aggregate counters. Operator proxy/host logging, retention, disclosure
and useful feedback review remain separate responsibilities. The service is
single-operator, not a multi-tenant storage isolation product.

## Limits and persistence

Standalone application/export ceiling: 512 MiB. Generated kit TLS edge default:
128 MiB; configure a larger or narrower product scope consistently and render
updated config. The verifier has four upload slots and checks one file at a
time. An upload must keep
at least 32 KiB/s after its first five seconds, or it ends with 408
`upload_too_slow` about ten seconds after it started. Busy requests return 429
with `Retry-After`; an internal failure is 503 and a deadline 504, both
`not_checked`. Unsupported content and exhausted scans
are not successful negatives. Do not promise throughput from a single positive
scan. Configure and validate capacity for the actual deployment.

A check that finds the model busy waits for its turn with its request open. The
order is first come, first served, except that one client gets no second turn in
a row while another client waits. A check that waited 400 seconds gets 429
`verifier_busy`; a client that closes the connection gives up its place. A check
keeps its upload slot while it waits, so at most three wait, and further uploads
get 429 `upload_slots_busy`. The kit edge lets one address hold two slots.
Record lookups and feedback do not wait for checks.

The edge tells clients apart by a number from 0 to 99 that it derives from the
address (`X-Ariadne-Client-Group`). The verifier keeps it in memory for the
order only and never receives or logs the address. Two clients with the same
number, or requests without it, are served in order of arrival. Users behind one
shared address count as one client.

Every proxy in front must wait longer than 400 seconds plus the verification
deadline. `kit render` writes that value for the kit edge; run it for an existing
kit and copy the new `kit-proxy.conf` at the same time. A public edge with a
shorter timeout ends waiting checks early.

The verifier needs temporary space for four uploads of the largest allowed size
plus 64 MiB. `kit init` and `kit render` derive the `/tmp` size and the memory
limit from `max_upload_mb` (128 MiB: 576 MiB and 3,136 MiB; 512 MiB: 2,112 MiB
and 4,672 MiB). An upload that does not fit gets 503 `temporary_storage_full`
with `Retry-After` before its body is read.

Mount the registry directory read-only in the verifier and writable only to the
exporter. The reference writer uses rollback journaling; never use `immutable=1`
on a live database. A separate WAL configuration requires sidecars or a managed
reader snapshot. Persistent state, backup/restore, crash reconciliation and
service availability need operator evidence. The kit tests restart persistence,
not universal power-loss recovery or production backups.

A registry failure limits recovery only. `/verify` and `ariadne verify` still
return the watermark and C2PA results. `recovery.status` separates the cases:

| `recovery.status` | Meaning |
|---|---|
| `found` / `unknown_id` | The lookup completed |
| `registry_unavailable` | The registry could not be read (`registry_busy`, `registry_error`, `not_retried`); nothing is known about the ID |
| `not_attempted`, reason `registry_not_configured` | No registry was supplied |
| `not_attempted` | No confirmed ID to look up; see `watermark.status` |

Verification waits up to 3 seconds for a locked registry, exports up to 30.
The CLI exits 2 when a lookup failed. `/records/{id}` returns 503 in both the
unavailable and the not-configured case. An export stops if its registry fails.

## Extra read regions for video

The verifier reads the full frame first. Only a completed `not_found` opens a
second pass over fixed parts of the picture: the content without black bars,
the central 16:9 band of a vertical file, and the central 9:16 column of
anything wider. The regions depend on the frame alone. No claim, profile,
registry record or expected ID chooses them.

An ID from a region counts after two equal reads of that region on different
frames. One read is not reported as an ID; it stays in
`watermark.search.extra_regions.observed_ids`. Reads of different regions are
never added together. Both passes share the 2,000-read and 120-second limits.
If they run out during the second pass, `extra_regions.complete` is `false` and
the result covers the full frame only.

The second pass makes an unmarked file slower. A 10-second unmarked clip at
30 fps took 67 s at 720p and 82 s at 1080p on two CPU cores, against 36 s and
45–49 s without it (one clip per size, 2026-12-30). The longest clip that still
gets a complete full-frame answer did not change.

This helps when the whole marked picture was placed inside a larger frame. It
does not recover a mark after the marked picture itself was cropped.

Follow [production onboarding](production-onboarding.md) and retain the
[operator record](../compliance/operator-evidence-template.md). Public TLS/DNS,
accessibility, long-running load and real CA/TSA arrangements were not supplied
by the development-credential qualification.
