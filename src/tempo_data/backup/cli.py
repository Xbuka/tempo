"""`tempo-backup`: run the daily job, restore downloaded objects, create the signing key."""

from __future__ import annotations

import argparse
import base64
import json
import subprocess
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tempo_data.backup import objects, restore, run


def new_signing_key(service: str) -> str:
    """Store a new private key in the Keychain and return the public key, which is not secret."""
    if not service.replace(".", "").replace("-", "").isalnum():
        raise ValueError("bad service name")
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    # `security -i` reads commands from stdin, so the key never appears in a process list.
    command = f"add-generic-password -a tempo -s {service} -w {base64.b64encode(private).decode()}"
    subprocess.run(["security", "-i"], input=command + "\n", text=True, check=True)
    # `security -i` may not report a failed command, so read the key back.
    if run.keychain_secret(service) != private:
        raise ValueError("the Keychain did not keep the new key; is the service already there?")
    public = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return public.decode()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tempo-backup", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    job = commands.add_parser("run", help="split, encrypt, sign and upload what is new")
    job.add_argument("--config", type=Path, required=True)
    drill = commands.add_parser("restore", help="verify and decrypt downloaded objects")
    drill.add_argument("--objects", type=Path, required=True, help="folder of downloaded objects")
    drill.add_argument("--identity", type=Path, required=True, help="age private key file")
    drill.add_argument("--verify-key", type=Path, required=True, help="signing public key (PEM)")
    drill.add_argument("--out-dir", type=Path, required=True)
    signing = commands.add_parser("new-signing-key", help="macOS: create the signing key")
    signing.add_argument("--keychain-service", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            try:
                job = run.job_from_config(args.config)
            except Exception as exc:  # under launchd nobody reads stderr
                run.notify(f"backup could not start: {run.describe(exc)}")
                return 2
            return run.run(job)
        if args.command == "new-signing-key":
            print(new_signing_key(args.keychain_service), end="")
            return 0
        verify_key = serialization.load_pem_public_key(args.verify_key.read_bytes())
        files = sorted(p for p in args.objects.rglob("*") if p.is_file())
        result = restore.restore(
            files, args.out_dir, verify_key, lambda c: objects.age_decrypt(c, args.identity)
        )
    except Exception as exc:  # the class only: a message or traceback can hold a secret
        print(f"HG-BACKUP: {type(exc).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    bad = result["bad_objects"] or result["mismatched"] or result["incomplete_batches"]
    bad = bad or result["chain_gaps"]
    return 1 if bad or not result["entries"] + result["batches"] else 0


if __name__ == "__main__":
    sys.exit(main())
