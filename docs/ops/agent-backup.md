# Agent data backup on the Mac (`tempo-backup`)

Implements LAG-ADR-011 and LAG-ADR-012, phases 2 and 3. The job reads the agents' stores,
stages what is new, signs and encrypts it with `age`, and uploads it with a credential that
can only create objects. Nothing runs until the owner installs it.

## Keys

| Key | Kind | Private half lives in |
| --- | --- | --- |
| raw | `age-keygen` | The owner's password manager plus one offline copy. Never on this Mac |
| CI | `age-keygen` | The `agent-backup` GitHub environment (phase 4) |
| signing | `tempo-backup new-signing-key` | macOS Keychain; the printed public key goes to Git |
| OCI API | `openssl` RSA pair | macOS Keychain; public half on the `boiuna-backup-mac` user |

Generate the raw key on another trusted machine.

**Deviation on the first install (2026-12-30, owner's choice):** the raw and CI `age` keys
were generated on this Mac and piped straight into 1Password documents, without being written
to disk. This differs from LAG-ADR-011: whoever can use the unlocked 1Password CLI on this Mac
can read the raw private key. The offline copy of the raw key is still to be made. To go back
to the rule, generate a new raw key elsewhere, change `raw_key` and delete
`work_dir/state.json` so that everything is sent again. Keep the old key while any backup
still needs it: files that no longer exist on the Mac cannot be sent again.

Keychain secrets are stored base64 encoded:

```bash
uv run tempo-backup new-signing-key --keychain-service tempo-backup-signing > signing.pub.pem
# OCI API key, in a private temporary directory that is deleted afterwards:
openssl genrsa -out oci.pem 3072 && openssl rsa -in oci.pem -pubout -out oci.pub.pem
echo "add-generic-password -a tempo -s tempo-backup-oci -w $(base64 -i oci.pem | tr -d '\n')" \
  | security -i
# With an administrator profile, register the public key; the answer shows the fingerprint.
oci iam user api-key upload --user-id <mac-user-ocid> --key-file oci.pub.pem
```

Keep the RSA key at 3072 bits: `security -i` limits the length of one line.

## Config

`~/.config/tempo-backup/config.json`, mode 600, never in Git. Get `fingerprint` from the
console or CLI after uploading the public API key.

```json
{
  "work_dir": "~/.local/state/tempo-backup",
  "region": "sa-saopaulo-1",
  "namespace": "<namespace>",
  "tenancy": "<tenancy-ocid>",
  "user": "<mac-user-ocid>",
  "fingerprint": "<api-key-fingerprint>",
  "buckets": { "raw": "<raw-bucket>", "run_record": "<records-bucket>" },
  "raw_key": "<raw-age-public-key>",
  "ci_key": "<ci-age-public-key>",
  "keychain": { "api_key": "tempo-backup-oci", "signing_key": "tempo-backup-signing" },
  "run_records_dirs": ["<path>"],
  "sources": "~/.config/tempo-backup/sources.json"
}
```

`sources` adds or replaces stores (`name`, `kind`, `root`, `pattern`, `follow`, a list of absolute
folders). A linked file is read only when its target is the owner's own file inside the store or inside a `follow`
folder; the default `pi` store follows links into `/tmp`, which macOS empties. A link that
points elsewhere raises the read alert; a broken one is only counted (`broken_links`). Codex, Freebuff,
`hook_events` and Antigravity conversation databases have no default: add them, or leave
`sources` out and they are not backed up.

Optional: `object_bytes` (default 128 MB of plaintext per object) and `caps` (per class,
`objects` and `bytes` a day; defaults 100 objects and 2 GB for raw, 20 and 200 MB for
records). The Always Free tenancy holds 20 GB in all.

## Schedule

`~/Library/LaunchAgents/dev.boiuna.tempo-backup.plist`, with absolute paths:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
  <key>Label</key><string>dev.boiuna.tempo-backup</string>
  <key>ProgramArguments</key><array>
    <string>/path/to/mise</string><string>exec</string><string>--</string>
    <string>uv</string><string>run</string><string>tempo-backup</string>
    <string>run</string><string>--config</string><string>/path/to/config.json</string>
  </array>
  <key>WorkingDirectory</key><string>/path/to/tempo</string>
  <key>StartCalendarInterval</key>
  <dict><key>Hour</key><integer>13</integer><key>Minute</key><integer>0</integer></dict>
  <key>StandardErrorPath</key><string>/path/to/tempo-backup.log</string>
</dict></plist>
```

`launchctl bootstrap gui/$(id -u) <plist>` turns it on; `launchctl bootout` turns it off.

## Alerts and state

Every run ends with one dated line in `tempo-backup.log` (standard error): the exit code, the
counts, the kinds of read error and how many `run_records_dirs` are configured. With none, no
run record is backed up and no alert is raised. `linked_file_not_followed` means a store links
to files outside itself and its `follow` folders: add the folder to `follow` in `sources`,
repeating the `/tmp` and `/private/tmp` entries, which a given `follow` replaces.

A macOS notification says when the run could not start or failed, a source could not be read
or is missing, a daily cap was reached, or no raw upload was confirmed for 3 days. A capped
or failed class keeps its staged batch in `work_dir/tempo-backup.d` (plaintext, owner-only)
and resumes from it; the other class goes on. A batch built for other keys, or on a state
that is gone, is dropped and staged again. If the raw key is replaced because it was lost,
also delete `work_dir/state.json` so that everything is sent again.

A batch dropped half sent leaves its objects in the bucket (the Mac cannot delete them), and
the drill then reports it in `incomplete_batches`. Check that a later batch of the same class
holds the data, and remove the leftovers with an administrator credential. Do not change the
buckets, namespace or region while a batch is waiting.

## Restore drill (phase 3 is done only after it; repeat every 6 months)

On a trusted machine with the raw private key, download the objects with an administrator
credential (the Mac credential cannot read), then:

```bash
oci os object bulk-download -bn <raw-bucket> --download-dir objects
uv run tempo-backup restore --objects objects --identity raw-key.txt \
  --verify-key signing.pub.pem --out-dir restored
```

It verifies each signature before decrypting, checks every checksum, runs
`PRAGMA integrity_check` on full SQLite copies and prints counts. Entries stay in one folder
per batch; each batch's `manifest.json` names the previous confirmed batch. A missing
batch in the middle shows as `chain_gaps`, so download the whole bucket. A missing last batch
cannot show there: compare `newest` with the date of the last run.
