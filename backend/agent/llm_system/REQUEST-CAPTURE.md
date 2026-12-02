# Independent request capture

Capture remains off until an authenticated owner explicitly enables a conversation.
The default window is 86,400 seconds, 200 attempts and 128 MiB. Expiry stops new
records; reading status neither extends the window nor deletes existing records.
The archive is separate from the product database:
`$FLOPS_DATA_DIR/llm-request-capture/requests.sqlite3` (the default data directory
is `/home/ubuntu/database`). Directory permissions are 0700; database/WAL/SHM are
0600. The writer queue remains bounded at eight jobs and 32 MiB.

## Storage and consent

Schema 3 supports these explicit per-record `encoding` values:

| Encoding | Body and context | Analysis |
| --- | --- | --- |
| `plaintext-http-v1` | Captured body bytes in `payload_plaintext`, private analysis JSON bytes in `context_plaintext` | Direct local analysis, no conversation key |
| `aes256gcm-kconv-v1` | `payload_ciphertext` and `context_ciphertext` | Requires an already authorized conversation key |
| `aes256gcm-agent-run-v1` | Ciphertext scoped to the owner, conversation, Agent binding and key revision, run and attempt | Requires a live authorized Core session |

The owner `steven` explicitly authorized plaintext diagnostic storage. The
`PLAINTEXT_CAPTURE_OWNERS` policy applies that consent only to this owner and
does not enable any conversation. Existing active windows retain their generation,
expiry and limits. Other owners retain encrypted capture and its key requirement.
Unencrypted product conversations are eligible for the consenting owner; product
conversation encryption is not changed.

Schemas 1 and 2 are readable without migration. The first actual diagnostic write lazily
adds missing columns in a transaction; it does not decrypt, replace or delete old
records. The encrypted encoding keeps its original v1 AAD independently of the
database schema version. `stored_bytes` counts new records of either encoding;
capacity accounting falls back to legacy `encrypted_bytes` for old rows. Plaintext
records have an explicit SHA-256 checksum, empty legacy ciphertext/HMAC fields,
and no key envelope. A checksum is an integrity aid, not authentication.

The capture hook reads final HTTPX `request.content` after the provider adapter,
native-history substitution and serializer. It never rewrites the outgoing body,
headers or cache identity. Main and context-summary operations retain their
owner/run/step/attempt/build association. Recommendation requests use their own
purpose and attempt records. Scoped recommendation Chat uses the same capture
controls; generic LiteLLM and tool-internal provider calls remain unsupported.

The archive stores byte-for-byte wire JSON when credential inspection finds no
sensitive values. For detected credentials, the archive masks structured fields
and credential-bearing text leaves and keeps the remaining request and response
summary. Actual tool schema declarations can name sensitive fields. Literal
defaults and examples containing credentials, credential-like strings and echoed
transport credentials are removed from the archived copy. Uninspectable request
bodies are skipped. The provider still receives its original request unchanged.

The private analysis context marks sanitized records as
`credential-redacted-json` and stores fixed categories without field names or
values. Size and integrity digests describe the archived copy. The analyzer
reports `credential_redacted` and excludes those records from byte-prefix
comparisons. HTTP headers and keys are outside the recorded body. Inspection
covers recognized credential shapes, field names and known values. Arbitrary
free text can still contain private content. Plaintext archives require private
filesystem access.

## Existing controls and counters

All endpoints require the authenticated conversation owner:

- `GET /api/conversations/{id}/request-capture`: effective status and counters.
- `POST .../start`: explicit start; `{}` uses 24h / 200 attempts / 128 MiB.
- `POST .../stop`: stop and retain records.
- `GET .../records?after=0&limit=1`: owner-only export, at most five records.
- `DELETE .../records`: explicitly delete that conversation's records and control.

Status reports `storage_encoding`, `requires_conversation_key`, `encryption`,
actual `schema_version` and effective `enabled`. Record export base64-encodes both
plaintext and ciphertext BLOB columns to preserve the archived bytes; base64 is not
encryption. Clients must use each record's `encoding`, not the current scope mode.

`process_counters` contains current-process counters. `persistent_skip_counts`
adds best-effort counts for missing keys, oversized bodies, credential protection
and capture errors. Only fixed reason labels and counts persist in the independent
DB. They reset with a new generation; no history is retroactively reconstructed.
Counter writes use the same bounded queue, so queue/storage failures can still
lose counters. An empty counter map is not proof of zero missing attempts.

## Read-only analysis

```sh
python backend/scripts/analyze_request_capture.py \
  --db /home/ubuntu/database/llm-request-capture/requests.sqlite3 \
  --user OWNER --conversation CONVERSATION --after 0 --through MAX_SEQ
```

SQLite opens with `mode=ro` and `PRAGMA query_only`. New plaintext records are
compared automatically in memory. Output contains counts, safe structural paths,
block types, lengths, public-prefix lengths and section equality; it never prints
body text, arbitrary schema keys, headers or keys. The analyzer does not bridge an
unreadable record, a capture generation, model, purpose or build boundary.

Legacy ciphertext is reported as `legacy_encrypted_no_key` unless a legitimate
already-open `--key-fd` is supplied. The analyzer does not discover/export keys or
provide an authorization channel. New plaintext records require no such step.
HTTP byte/item prefixes are not the provider-rendered token prefix and do not
reveal internal cache routing. Use absolute input and cached tokens as well as
ratios, and distinguish unknown usage from explicit zero.

For Agent-scoped records replace `--db PATH` with `--core-url http://127.0.0.1:PORT`.
The authenticated server filters retired binding and key revisions, including revoked
receipt scopes. Core revalidates the binding and export before opening records.
The analyzer still prints structure and counters only. Advance an export cursor
even when all rows on a page were filtered. Copies already exported cannot be recalled.

Use SQLite backup against a read-only source for an independent backup; copying
only the main file while WAL is active is not a consistent backup. This now copies
plaintext private content as well, so retain private permissions. Deleting records
does not remove old backups or immediately erase all historical SQLite pages.
