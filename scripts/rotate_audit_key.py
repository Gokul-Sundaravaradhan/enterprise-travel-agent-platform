"""Rotate the audit checkpoint signing key.

Generates an Ed25519 key pair in memory, pipes the private PEM to ``gcloud secrets versions add`` on stdin and writes
only the public key, as ``security/audit-<key_id>.pem``, for a reviewed commit. The private key is never written to
disk, printed or passed as a command line argument.

BEFORE running it, pin the Terraform variable ``audit_signing_key_version`` to the current version number and apply.
With ``latest``, the next signer run would use the new key before its public key is deployed.

    python scripts/rotate_audit_key.py --dry-run
    python scripts/rotate_audit_key.py --project my-gcp-project

``--dry-run`` calls no ``gcloud`` command and writes nothing unless ``--output-dir`` is given.
"""

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from common.audit.keys import DEFAULT_PUBLIC_KEYS_DIR, SigningKey  # noqa: E402

DEFAULT_SECRET_ID = "travel-agent-audit-signing-key"
GCLOUD_TIMEOUT_SECONDS = 120


def _name(value: str) -> str:
    # gcloud is a batch file on Windows, so keep shell metacharacters out of its arguments.
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]*", value):
        raise argparse.ArgumentTypeError("use letters, digits, '.', ':', '_' and '-' only")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Rotate the audit checkpoint signing key.")
    parser.add_argument("--project", type=_name, help="GCP project ID (required unless --dry-run)")
    parser.add_argument("--secret-id", type=_name, default=DEFAULT_SECRET_ID)
    parser.add_argument("--output-dir", type=Path, help=f"public key directory (default: {DEFAULT_PUBLIC_KEYS_DIR}/)")
    parser.add_argument("--dry-run", action="store_true", help="do not call gcloud")
    return parser


def _write_public_key(directory: Path, key: SigningKey) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"audit-{key.key_id}.pem"
    with path.open("x", encoding="ascii", newline="\n") as handle:
        handle.write(key.public_key_pem())
    return path


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.dry_run and not args.project:
        parser.error("--project is required unless --dry-run is given")

    gcloud = None
    if not args.dry_run:
        gcloud = shutil.which("gcloud")
        if gcloud is None:
            print("error: gcloud is not on PATH", file=sys.stderr)
            return 2

    private_key = Ed25519PrivateKey.generate()
    key = SigningKey(private_key)
    command = ["secrets", "versions", "add", args.secret_id, "--data-file=-"]
    command.append(f"--project={args.project or 'PROJECT_ID'}")

    print(f"key id: {key.key_id}")
    if args.dry_run:
        print("before a real run: pin audit_signing_key_version to the current version number and apply.")
        print(f"dry run, not executed: gcloud {' '.join(command)}")
        if args.output_dir:
            path = _write_public_key(args.output_dir, key)
            print(f"wrote {path} (throwaway: its private key is discarded, do not commit it)")
        else:
            print(key.public_key_pem(), end="")
        return 0

    # Public key first: if it cannot be written, no secret version is created.
    path = _write_public_key(args.output_dir or REPO_ROOT / DEFAULT_PUBLIC_KEYS_DIR, key)
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    try:
        result = subprocess.run([gcloud, *command], input=private_pem, timeout=GCLOUD_TIMEOUT_SECONDS, check=False)
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        print(
            f"error: gcloud was interrupted and a version may exist. {path} was kept. "
            f"Check: gcloud secrets versions list {args.secret_id} --project={args.project}",
            file=sys.stderr,
        )
        return 2
    except OSError:
        path.unlink()
        print("error: gcloud could not be started; the public key file was removed", file=sys.stderr)
        return 2
    if result.returncode != 0:
        path.unlink()
        print(
            "error: gcloud failed; the public key file was removed. Before retrying, check that no version was added: "
            f"gcloud secrets versions list {args.secret_id} --project={args.project}",
            file=sys.stderr,
        )
        return 2

    print(f"wrote {path}")
    print("next steps (docs/runbooks/audit_trail.md, section 4):")
    print("0. audit_signing_key_version must have been pinned to the previous version BEFORE this script ran.")
    print(
        "   If it still says latest, set it to the previous version number and apply now, before the next signer run."
    )
    print("1. commit the public key (keep the old ones), build an ops image that contains it and set ops_image.")
    print("2. set audit_signing_key_version to the new version number and apply.")
    print("3. after a successful signer run and a clean archive state, destroy the superseded secret version.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
