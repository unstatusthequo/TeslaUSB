# Keep a signed incident outside the Pi

This optional command runs on a trusted Mac or Linux computer. It handles one [signed export](operator/INCIDENTS.md#export-and-check-a-portable-incident) at a time. It never joins the Pi's upload queue, changes cleanup eligibility or releases local originals.

| Result | What you have checked |
| --- | --- |
| Local `protected` | The vault has the selected originals on the Pi. Loss of the card can destroy them. |
| Ordinary cloud verification | Paths and sizes, with hashes where available. It gives no retention guarantee. |
| `preview` | The signed ZIP matches the pinned key and saved export SHA-256. No AWS connection. |
| `immutable` | The exact S3 version restored and verified. S3 reported compliance retention through the requested future UTC deadline at check time. |
| `unverified` | Store found a version but could not verify the bytes. Save the ID for recovery. Exit 1. |
| `retention_unverified` | The store read-back verified, but the retention evidence failed. Save the ID and check permissions. Exit 1. |
| `restored_only` | Restore saved a verified ZIP without matching lock evidence. Exit 3. |

## Try it without an account

Run `python3 -m pytest -q tests/test_incident_retention.py` in the Linux test environment. The tests use synthetic exports and an in-memory store. They simulate outages, expired credentials, an interrupted reply, rejected overwrite and deletion, and recovery. They use no AWS SDK or account. **Never test deletion or overwriting on a real incident.**

On the workstation, run `python3 -I tests/incident_retention_sdk.py` with Python 3.11 or later, `cryptography` and `boto3`. It copies the four recovery files to an isolated directory, blocks network access and supplies synthetic HTTP responses to the real SDK. This exercises a conditional write conflict, failed reads and a complete restore. Neither test checks live AWS enforcement.

## Review the cost and control before opting in

Choose a separate, private, versioned Amazon S3 general purpose bucket with [Object Lock](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock.html) already enabled. Use a standard AWS region and a bucket name without dots. Keep account access and recovery credentials independent of the Pi. The command creates no bucket and changes no bucket settings.

- **A confirmed upload can incur irreversible costs.** Compliance mode prevents deletion of that version or shortening its retention period, even by account root. Anyone with sufficient access can still hide it with a newer version or delete marker. The account owner controls read access. Losing the account or encryption key can make recovery impossible.
- Expiry permits deletion. It does not remove data or end billing. Other policies or legal holds may keep the object longer. Budget for storage until removal, requests, any key charges and data transfer for a full read-back and subsequent restores. Check [regional prices](https://aws.amazon.com/s3/pricing/). The preview estimates storage in GiB-days through expiry and shows the combined bytes for one upload and read-back. It gives no dollar quote.
- The ZIP contains unencrypted originals. Review embedded location and telemetry, optional fields and file names. Use a trusted private temporary directory and leave room for the entire ZIP, up to 5 GiB. Use an unmetered connection. The Pi's network policy cannot govern this computer.

## Preview offline

Use Python 3.11 or later with `cryptography`. Copy the ZIP to a regular file on the computer. Verify the system clock. Set the shell variables below from your own account details and the independent records you saved at setup and export. Use the 12-digit bucket owner account ID, an absolute UTC deadline in `YYYY-MM-DDTHH:MM:SSZ` format, the full public key and the export's `artifact_sha256`.

From the repository root, prepare the arguments in Bash or Zsh.

```bash
target=(--bucket "$bucket" --owner "$account" --region "$region"
        --until "$deadline" --public-key "$pin" --sha256 "$digest")
python3 scripts/web/retain_incident.py store incident.zip "${target[@]}"
```

Check the account, region, bucket, object key, size, deadline, cost and deletion warning. Compare `id` and `previous` with your saved incident ID and pre-export head. Stop on any mismatch. Save the preview securely outside the Pi and bucket. The confirmation digest binds the fixed terms and signed content. Remaining days and storage estimates change with time.

## Opt in to a real lock

**Skip this step for tests.** Install a current `boto3` on the owner computer. The offline SDK check used 1.45.3. Use a trusted standard AWS profile with short-lived access. Keep credentials out of arguments and off the Pi. Allow bucket checks and version listing (`s3:ListBucket`, `s3:ListBucketVersions`), creation with retention (`s3:PutObject`, `s3:PutObjectRetention`) and version reads with retention metadata (`s3:GetObjectVersion`, `s3:GetObjectRetention`). Your encryption settings may require key access. No deletion permission is needed.

Only after reviewing the preview, set `confirmation` to its exact `confirm` value. Running this command can lock a paid copy.

```bash
python3 scripts/web/retain_incident.py store incident.zip "${target[@]}" --confirm "$confirmation"
```

The command checks the owner and region, lists versions under the digest-based key and creates a version only if absent, using a conditional write. A retry reuses the single existing version. Ambiguous history stops the operation. The command downloads the exact version to temporary storage, compares the S3 SHA-256 and checks the complete ZIP digest, signature, inventory and every original's size and hash. It checks the S3 lock mode and exact deadline against the provider date and local clock.

Require exit code zero and `immutable`. Save the full receipt, especially `version`, separately with the original pins. It records a point-in-time result. It is unsigned and cannot prove continued availability. The check trusts the computer, AWS and its authenticated response. It never attempts a destructive probe.

**On failure**, keep the local ZIP and vault. Save any JSON returned on standard output even on exit 1. A known version ID can help recovery. A partial receipt does not establish immutability. The lock may already exist even if the connection failed. Check the version history, free space, clock and permissions. Reconnect or renew expired access and repeat the same confirmed command. Avoid changing the deadline or generating another export. If multiple versions or a delete marker exist, identify the intended version independently and use the recovery command.

## Recover without the Pi

On another trusted computer, install the same dependencies. Use a trusted checkout or copy all four files from `scripts/web` in their original layout. Keep `retain_incident.py`, `verify_incident.py`, `services/__init__.py` and `services/incident_evidence.py` together. Run the examples from the directory above `scripts`. Rebuild the `target` array from the independent records and set `version` to the saved version ID. Use a new file name in a private directory on a filesystem that supports hard links.

```bash
python3 scripts/web/retain_incident.py restore recovered.zip "${target[@]}" --version="$version"
python3 scripts/web/verify_incident.py recovered.zip --public-key "$pin"
```

Restore reads only that version. It publishes the verified file without replacing an existing path. Check the exit code after each command. Restore returns 0 for `immutable` and 3 for `restored_only`. An expired, extended or missing lock, or an invalid provider date, cannot confirm the exact deadline you approved. Compare the ID, pre-export head and digest even if the restore succeeds. Keep independent copies and investigate any missing evidence.

A forced termination can leave a private `.teslausb-restore-*` file in the destination directory. Treat it as incomplete. If the final directory sync fails, the verified file may already exist. Check it with the offline verifier before choosing a new output name.
