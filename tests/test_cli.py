import subprocess
import sys
from importlib.metadata import version

from typer.testing import CliRunner

from microsre.cli import app


def test_help_describes_project_and_version_option() -> None:
    result = CliRunner().invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "MicroSRE" in result.output
    assert "故障诊断" in result.output
    assert "--version" in result.output


def test_no_arguments_shows_help() -> None:
    result = CliRunner().invoke(app, [])

    assert result.exit_code == 0
    assert "--help" in result.output
    assert "--version" in result.output


def test_version_matches_package_metadata() -> None:
    result = CliRunner().invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.output.strip() == f"MicroSRE {version('microsre')}"


def test_unknown_option_is_rejected() -> None:
    result = CliRunner().invoke(app, ["--unknown"])

    assert result.exit_code == 2
    assert "--unknown" in result.output


def test_module_entrypoint_reports_installed_version() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "microsre", "--version"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"MicroSRE {version('microsre')}"
