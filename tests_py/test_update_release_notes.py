from __future__ import annotations

from pathlib import Path

import pytest

from scripts.update_release_notes import (
    END_MARKER,
    START_MARKER,
    main,
    merge_release_notes,
    render_image_section,
)

SAMPLE_TAG = "v1.0.1"
SAMPLE_DIGEST = "sha256:" + "a" * 64
SAMPLE_DIGEST_NEW = "sha256:" + "b" * 64
SAMPLE_IMAGE_REF = (
    f"rg.fr-par.scw.cloud/registry-documentia-shared/docia-dbt:{SAMPLE_TAG}"
)
SAMPLE_PINNED_REF = f"{SAMPLE_IMAGE_REF}@{SAMPLE_DIGEST}"
SAMPLE_PINNED_REF_NEW = f"{SAMPLE_IMAGE_REF}@{SAMPLE_DIGEST_NEW}"


class TestRenderImageSection:
    def test_renders_expected_markdown_table(self) -> None:
        section = render_image_section(
            tag=SAMPLE_TAG,
            digest=SAMPLE_DIGEST,
            image_ref=SAMPLE_IMAGE_REF,
            pinned_ref=SAMPLE_PINNED_REF,
        )

        expected = "\n".join(
            [
                START_MARKER,
                "## Container Image (Scaleway Registry)",
                "",
                "| Field | Value |",
                "| --- | --- |",
                f"| **Tag** | `{SAMPLE_TAG}` |",
                f"| **Digest (SHA256)** | `{SAMPLE_DIGEST}` |",
                f"| **Image (tagged)** | `{SAMPLE_IMAGE_REF}` |",
                f"| **Image (pinned)** | `{SAMPLE_PINNED_REF}` |",
                END_MARKER,
            ]
        )
        assert section == expected

    def test_accepts_semver_prerelease_tag(self) -> None:
        tag = "v1.2.0-rc.1"
        image_ref = f"rg.fr-par.scw.cloud/registry-documentia-shared/docia-dbt:{tag}"
        pinned_ref = f"{image_ref}@{SAMPLE_DIGEST}"

        section = render_image_section(
            tag=tag,
            digest=SAMPLE_DIGEST,
            image_ref=image_ref,
            pinned_ref=pinned_ref,
        )

        assert f"| **Tag** | `{tag}` |" in section
        assert f"| **Image (pinned)** | `{pinned_ref}` |" in section

    @pytest.mark.parametrize(
        "bad_tag",
        [
            "",
            "latest",
            "1.0.1",
            "v1.0",
            "v1.0.1\n",
            "v1.0.1 | injected",
            "v1.0.1`",
        ],
    )
    def test_rejects_invalid_tag(self, bad_tag: str) -> None:
        image_ref = f"rg.fr-par.scw.cloud/ns/docia-dbt:{bad_tag}"
        with pytest.raises(ValueError, match="Invalid SemVer tag"):
            render_image_section(
                tag=bad_tag,
                digest=SAMPLE_DIGEST,
                image_ref=image_ref,
                pinned_ref=f"{image_ref}@{SAMPLE_DIGEST}",
            )

    @pytest.mark.parametrize(
        "bad_digest",
        [
            "",
            "sha256:1234",
            "sha256:" + "A" * 64,
            "sha256:" + "g" * 64,
            "md5:" + "a" * 64,
            f"{SAMPLE_DIGEST}\n",
            f"{SAMPLE_DIGEST}|injected",
        ],
    )
    def test_rejects_invalid_digest(self, bad_digest: str) -> None:
        with pytest.raises(ValueError, match="Invalid SHA256 digest"):
            render_image_section(
                tag=SAMPLE_TAG,
                digest=bad_digest,
                image_ref=SAMPLE_IMAGE_REF,
                pinned_ref=f"{SAMPLE_IMAGE_REF}@{bad_digest}",
            )

    @pytest.mark.parametrize(
        "bad_image_ref",
        [
            "",
            f"rg.fr-par.scw.cloud/ns/docia-dbt :{SAMPLE_TAG}",
            f"rg.fr-par.scw.cloud/ns/docia-dbt\n:{SAMPLE_TAG}",
            f"rg.fr-par.scw.cloud/ns/docia-dbt`|:{SAMPLE_TAG}",
            f"rg.fr-par.scw.cloud/ns/docia-dbt|foo:{SAMPLE_TAG}",
            "rg.fr-par.scw.cloud/ns/docia-dbt:v9.9.9",
        ],
    )
    def test_rejects_invalid_image_ref(self, bad_image_ref: str) -> None:
        with pytest.raises(ValueError, match="Invalid image reference"):
            render_image_section(
                tag=SAMPLE_TAG,
                digest=SAMPLE_DIGEST,
                image_ref=bad_image_ref,
                pinned_ref=f"{bad_image_ref}@{SAMPLE_DIGEST}",
            )

    @pytest.mark.parametrize(
        "bad_pinned_ref",
        [
            "",
            SAMPLE_IMAGE_REF,
            f"{SAMPLE_IMAGE_REF}@{SAMPLE_DIGEST_NEW}",
            f"other.registry/docia-dbt:{SAMPLE_TAG}@{SAMPLE_DIGEST}",
            f"{SAMPLE_PINNED_REF}\n| injected |",
        ],
    )
    def test_rejects_inconsistent_pinned_ref(self, bad_pinned_ref: str) -> None:
        with pytest.raises(ValueError, match="Inconsistent pinned reference"):
            render_image_section(
                tag=SAMPLE_TAG,
                digest=SAMPLE_DIGEST,
                image_ref=SAMPLE_IMAGE_REF,
                pinned_ref=bad_pinned_ref,
            )


class TestMergeReleaseNotes:
    def test_merge_into_empty_body(self) -> None:
        section = render_image_section(
            SAMPLE_TAG, SAMPLE_DIGEST, SAMPLE_IMAGE_REF, SAMPLE_PINNED_REF
        )
        assert merge_release_notes("", section) == f"{section}\n"
        assert merge_release_notes("   \n\t\r\n", section) == f"{section}\n"

    def test_merge_appends_to_existing_body_without_markers(self) -> None:
        section = render_image_section(
            SAMPLE_TAG, SAMPLE_DIGEST, SAMPLE_IMAGE_REF, SAMPLE_PINNED_REF
        )
        body = "## What's Changed\r\n- Fix dbt model\r\n"

        merged = merge_release_notes(body, section)

        assert merged == f"## What's Changed\n- Fix dbt model\n\n{section}\n"

    def test_merge_replaces_existing_block_preserving_surrounding_text(self) -> None:
        old_section = render_image_section(
            SAMPLE_TAG, SAMPLE_DIGEST, SAMPLE_IMAGE_REF, SAMPLE_PINNED_REF
        )
        new_section = render_image_section(
            SAMPLE_TAG, SAMPLE_DIGEST_NEW, SAMPLE_IMAGE_REF, SAMPLE_PINNED_REF_NEW
        )
        existing = (
            f"## Highlights\n- Item 1\n\n{old_section}\n\n"
            "## Full Changelog\nhttps://example.invalid/compare/v1.0.0...v1.0.1"
        )

        merged = merge_release_notes(existing, new_section)

        assert merged == (
            f"## Highlights\n- Item 1\n\n{new_section}\n\n"
            "## Full Changelog\nhttps://example.invalid/compare/v1.0.0...v1.0.1\n"
        )
        assert SAMPLE_DIGEST not in merged
        assert SAMPLE_DIGEST_NEW in merged

    def test_double_execution_is_idempotent(self) -> None:
        section = render_image_section(
            SAMPLE_TAG, SAMPLE_DIGEST, SAMPLE_IMAGE_REF, SAMPLE_PINNED_REF
        )
        for initial in ("", "## Release v1.0.1\n\nSome notes."):
            first = merge_release_notes(initial, section)
            second = merge_release_notes(first, section)
            assert second == first

    @pytest.mark.parametrize(
        "malformed_body",
        [
            f"Header\n{START_MARKER}\nmissing end",
            f"Header\nmissing start\n{END_MARKER}\n",
            f"{END_MARKER}\nreversed\n{START_MARKER}",
            f"{START_MARKER}\na\n{END_MARKER}\n{START_MARKER}\nb\n{END_MARKER}",
        ],
    )
    def test_rejects_malformed_markers(self, malformed_body: str) -> None:
        section = render_image_section(
            SAMPLE_TAG, SAMPLE_DIGEST, SAMPLE_IMAGE_REF, SAMPLE_PINNED_REF
        )
        with pytest.raises(ValueError, match="Malformed release notes markers"):
            merge_release_notes(malformed_body, section)

    def test_rejects_image_section_without_markers(self) -> None:
        with pytest.raises(ValueError, match="Image section must start"):
            merge_release_notes("existing", "plain text without markers")


class TestCli:
    def test_cli_end_to_end_and_idempotent_rerun(self, tmp_path: Path) -> None:
        input_file = tmp_path / "current.md"
        output_file = tmp_path / "updated.md"
        input_file.write_text("## Release v1.0.1\n\n- Bump version", encoding="utf-8")

        exit_code = main(
            [
                "--input",
                str(input_file),
                "--output",
                str(output_file),
                "--tag",
                SAMPLE_TAG,
                "--digest",
                SAMPLE_DIGEST,
                "--image-ref",
                SAMPLE_IMAGE_REF,
                "--pinned-ref",
                SAMPLE_PINNED_REF,
            ]
        )
        assert exit_code == 0
        first_output = output_file.read_text(encoding="utf-8")
        assert START_MARKER in first_output
        assert END_MARKER in first_output
        assert SAMPLE_PINNED_REF in first_output

        second_output_file = tmp_path / "updated_again.md"
        rerun_code = main(
            [
                "--input",
                str(output_file),
                "--output",
                str(second_output_file),
                "--tag",
                SAMPLE_TAG,
                "--digest",
                SAMPLE_DIGEST,
                "--image-ref",
                SAMPLE_IMAGE_REF,
                "--pinned-ref",
                SAMPLE_PINNED_REF,
            ]
        )
        assert rerun_code == 0
        assert second_output_file.read_text(encoding="utf-8") == first_output

    def test_cli_returns_nonzero_on_validation_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        input_file = tmp_path / "current.md"
        output_file = tmp_path / "updated.md"
        input_file.write_text("", encoding="utf-8")

        exit_code = main(
            [
                "--input",
                str(input_file),
                "--output",
                str(output_file),
                "--tag",
                SAMPLE_TAG,
                "--digest",
                "sha256:not-a-valid-digest",
                "--image-ref",
                SAMPLE_IMAGE_REF,
                "--pinned-ref",
                SAMPLE_PINNED_REF,
            ]
        )
        assert exit_code == 1
        assert "Invalid SHA256 digest" in capsys.readouterr().err
        assert not output_file.exists()

    def test_cli_returns_nonzero_on_missing_input_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        exit_code = main(
            [
                "--input",
                str(tmp_path / "does_not_exist.md"),
                "--output",
                str(tmp_path / "updated.md"),
                "--tag",
                SAMPLE_TAG,
                "--digest",
                SAMPLE_DIGEST,
                "--image-ref",
                SAMPLE_IMAGE_REF,
                "--pinned-ref",
                SAMPLE_PINNED_REF,
            ]
        )
        assert exit_code == 1
        assert "Error:" in capsys.readouterr().err
