"""Idempotent updater for GitHub Release notes with docia-dbt container metadata.

Pure Python 3.12 stdlib script executed by `.github/workflows/cd.yml` to append
or replace the Scaleway Container Registry image table inside a GitHub Release
body using HTML comment markers.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path

START_MARKER = "<!-- docia-dbt-image:start -->"
END_MARKER = "<!-- docia-dbt-image:end -->"

SEMVER_TAG_RE = re.compile(
    r"^v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?$"
)
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
IMAGE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:-]*$")


def validate_image_metadata(
    *,
    tag: str,
    digest: str,
    image_ref: str,
    pinned_ref: str,
) -> None:
    """Validate container image metadata before rendering Markdown."""
    if not SEMVER_TAG_RE.fullmatch(tag):
        raise ValueError(
            f"Invalid SemVer tag {tag!r}: expected format vMAJOR.MINOR.PATCH[-prerelease]."
        )

    if not DIGEST_RE.fullmatch(digest):
        raise ValueError(
            f"Invalid SHA256 digest {digest!r}: expected format sha256:<64 lowercase hex chars>."
        )

    if not IMAGE_REF_RE.fullmatch(image_ref) or not image_ref.endswith(f":{tag}"):
        raise ValueError(
            f"Invalid image reference {image_ref!r}: must contain only safe OCI characters and end with ':{tag}'."
        )

    expected_pinned_ref = f"{image_ref}@{digest}"
    if pinned_ref != expected_pinned_ref:
        raise ValueError(
            f"Inconsistent pinned reference {pinned_ref!r}: expected {expected_pinned_ref!r}."
        )


def render_image_section(
    tag: str,
    digest: str,
    image_ref: str,
    pinned_ref: str,
) -> str:
    """Render the idempotent Markdown block for the pushed container image."""
    validate_image_metadata(
        tag=tag,
        digest=digest,
        image_ref=image_ref,
        pinned_ref=pinned_ref,
    )
    return "\n".join(
        [
            START_MARKER,
            "## Container Image (Scaleway Registry)",
            "",
            "| Field | Value |",
            "| --- | --- |",
            f"| **Tag** | `{tag}` |",
            f"| **Digest (SHA256)** | `{digest}` |",
            f"| **Image (tagged)** | `{image_ref}` |",
            f"| **Image (pinned)** | `{pinned_ref}` |",
            END_MARKER,
        ]
    )


def merge_release_notes(existing_body: str, image_section: str) -> str:
    """Insert or replace the managed image section in a GitHub Release body."""
    section = image_section.replace("\r\n", "\n").strip()
    if not (section.startswith(START_MARKER) and section.endswith(END_MARKER)):
        raise ValueError(
            "Image section must start with START_MARKER and end with END_MARKER."
        )

    normalized = existing_body.replace("\r\n", "\n")
    start_count = normalized.count(START_MARKER)
    end_count = normalized.count(END_MARKER)

    if start_count == 0 and end_count == 0:
        if not normalized.strip():
            return f"{section}\n"
        return f"{normalized.rstrip()}\n\n{section}\n"

    if start_count != 1 or end_count != 1:
        raise ValueError(
            f"Malformed release notes markers: found {start_count} start marker(s) "
            f"and {end_count} end marker(s)."
        )

    start_idx = normalized.index(START_MARKER)
    end_idx = normalized.index(END_MARKER)
    if end_idx < start_idx:
        raise ValueError(
            "Malformed release notes markers: end marker precedes start marker."
        )

    before = normalized[:start_idx]
    after = normalized[end_idx + len(END_MARKER) :]
    merged = f"{before}{section}{after}"
    if not merged.endswith("\n"):
        merged = f"{merged}\n"
    return merged


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Idempotently update GitHub Release notes with docia-dbt container "
            "image tag and SHA256 digest."
        )
    )
    parser.add_argument(
        "--input",
        required=True,
        type=Path,
        help="Path to the file containing the current GitHub Release body.",
    )
    parser.add_argument(
        "--output",
        required=True,
        type=Path,
        help="Path where the updated GitHub Release body will be written.",
    )
    parser.add_argument(
        "--tag",
        required=True,
        help="Explicit SemVer image tag (e.g. v1.0.1).",
    )
    parser.add_argument(
        "--digest",
        required=True,
        help="Image digest in format sha256:<64 lowercase hex chars>.",
    )
    parser.add_argument(
        "--image-ref",
        required=True,
        help="Full tagged image reference (e.g. <registry>/docia-dbt:v1.0.1).",
    )
    parser.add_argument(
        "--pinned-ref",
        required=True,
        help="Full digest-pinned image reference (<image-ref>@<digest>).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        existing_body = args.input.read_text(encoding="utf-8")
        image_section = render_image_section(
            tag=args.tag,
            digest=args.digest,
            image_ref=args.image_ref,
            pinned_ref=args.pinned_ref,
        )
        updated_body = merge_release_notes(existing_body, image_section)
        args.output.write_text(updated_body, encoding="utf-8")
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
