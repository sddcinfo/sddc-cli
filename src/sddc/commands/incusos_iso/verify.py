"""IncusOS `verify-iso-signing` command: check EFI Authenticode sig."""

import os
import subprocess

import click

from sddc.output import SddcError

from ._core import _base_image

# ---------------------------------------------------------------------------
# verify-iso-signing command
# ---------------------------------------------------------------------------


@click.command(name="verify-iso-signing")
@click.option("--base-image", default=None, help="Path to IncusOS ISO to verify.")
def verify_iso_signing(base_image):
    """Verify the IncusOS ISO EFI binary is signed with the expected 2026 key.

    \b
    Extracts the ESP from the ISO, pulls the EFI binary using mcopy
    (mtools), and verifies its Authenticode signature against the
    known IncusOS 2026 signing certificate using sbverify.

    \b
    Prerequisites:
      - mtools (apt install mtools) for mcopy
      - sbsigntool (apt install sbsigntool) for sbverify
      - secure-boot/incusos-db-2026.der in the project directory
    """
    import tempfile

    from sddc.config import _PROJECT_DIR
    from sddc.iso_utils import parse_iso_gpt

    cert_path = _PROJECT_DIR / "secure-boot" / "incusos-db-2026.der"
    if not os.path.exists(cert_path):
        raise SddcError(f"Certificate not found: {cert_path}")

    if base_image is None:
        base_image = _base_image()

    if not os.path.exists(base_image):
        raise SddcError(f"ISO not found: {base_image}")

    click.echo(f"ISO: {base_image}")
    click.echo(f"Certificate: {cert_path}")

    # Parse ISO GPT to find ESP
    try:
        partitions = parse_iso_gpt(base_image)
    except Exception as e:
        raise SddcError(f"Cannot parse ISO GPT: {e}") from e

    esp = None
    for p in partitions:
        if p["is_esp"]:
            esp = p
            break

    if not esp:
        raise SddcError("No EFI System Partition found in ISO")

    click.echo(
        f"ESP: partition {esp['number']}, {esp['size_bytes'] / (1024 * 1024):.1f} MB at offset {esp['start_byte']}"
    )

    esp_tmpfile = None
    efi_tmpfile = None
    pem_tmpfile = None
    try:
        # Convert DER cert to PEM (sbverify requires PEM format)
        pem_fd, pem_tmpfile = tempfile.mkstemp(prefix="sddc_cert_", suffix=".pem")
        os.close(pem_fd)
        conv_result = subprocess.run(
            ["openssl", "x509", "-inform", "DER", "-in", str(cert_path), "-outform", "PEM", "-out", pem_tmpfile],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if conv_result.returncode != 0:
            raise SddcError(f"DER to PEM conversion failed: {conv_result.stderr.strip()}")

        # Extract ESP image from ISO
        esp_fd, esp_tmpfile = tempfile.mkstemp(prefix="sddc_esp_", suffix=".img")
        os.close(esp_fd)

        with open(base_image, "rb") as iso_f:
            iso_f.seek(esp["start_byte"])
            data = iso_f.read(esp["size_bytes"])

        with open(esp_tmpfile, "wb") as esp_f:
            esp_f.write(data)

        click.echo(f"Extracted ESP image ({len(data)} bytes)")

        # Extract EFI binary from ESP using mcopy
        efi_fd, efi_tmpfile = tempfile.mkstemp(prefix="sddc_efi_", suffix=".efi")
        os.close(efi_fd)

        try:
            result = subprocess.run(
                ["mcopy", "-i", esp_tmpfile, "::EFI/BOOT/BOOTX64.EFI", efi_tmpfile],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except FileNotFoundError:
            raise SddcError("mcopy not found. Install mtools: apt install mtools")

        if result.returncode != 0:
            raise SddcError(f"mcopy failed: {result.stderr.strip()}")

        efi_size = os.path.getsize(efi_tmpfile)
        click.echo(f"Extracted EFI binary ({efi_size} bytes)")

        verify_result = subprocess.run(
            ["sbverify", "--cert", pem_tmpfile, efi_tmpfile],
            capture_output=True,
            text=True,
            timeout=30,
        )

        # List signer details for informational output
        list_result = subprocess.run(
            ["sbverify", "--list", efi_tmpfile],
            capture_output=True,
            text=True,
            timeout=30,
        )

        if list_result.returncode == 0 and list_result.stdout.strip():
            click.echo("\nSigner details:")
            for line in list_result.stdout.strip().split("\n"):
                click.echo(f"  {line}")

        if verify_result.returncode == 0:
            click.echo("\nPASS: EFI binary is signed with IncusOS 2026 key")
        else:
            detail = verify_result.stderr.strip()
            msg = "EFI binary is NOT signed with IncusOS 2026 key"
            if detail:
                msg += f": {detail}"
            raise SddcError(msg)

    finally:
        if pem_tmpfile and os.path.exists(pem_tmpfile):
            os.unlink(pem_tmpfile)
        if esp_tmpfile and os.path.exists(esp_tmpfile):
            os.unlink(esp_tmpfile)
        if efi_tmpfile and os.path.exists(efi_tmpfile):
            os.unlink(efi_tmpfile)
