###############################################################################
# Kaegan Phillips
# November 5, 2026
#
# test_config.py
#
# Tests for loading environment files.
###############################################################################

import os

from sixsense.config import load_env_file

#------------------------------------------------------------------------------
def test_load_env_file_reads_values(tmp_path, monkeypatch):
    monkeypatch.delenv("SIXSENSE_TEST_KEY", raising=False)
    monkeypatch.delenv("SIXSENSE_TEST_QUOTED", raising=False)

    env_path = tmp_path / ".env"
    env_path.write_text(
        "# a comment\n"
        "\n"
        "SIXSENSE_TEST_KEY=abc123\n"
        "SIXSENSE_TEST_QUOTED = \"quoted value\"\n"
        "not a variable line\n",
        encoding="utf-8",
    )

    load_env_file(env_path)

    assert os.environ["SIXSENSE_TEST_KEY"] == "abc123"
    assert os.environ["SIXSENSE_TEST_QUOTED"] == "quoted value"

    # cleanup, since load_env_file writes to os.environ directly
    monkeypatch.delenv("SIXSENSE_TEST_KEY")
    monkeypatch.delenv("SIXSENSE_TEST_QUOTED")

#------------------------------------------------------------------------------
def test_load_env_file_does_not_overwrite_existing_variables(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("SIXSENSE_TEST_KEY", "from environment")

    env_path = tmp_path / ".env"
    env_path.write_text("SIXSENSE_TEST_KEY=from file\n", encoding="utf-8")

    load_env_file(env_path)

    assert os.environ["SIXSENSE_TEST_KEY"] == "from environment"

#------------------------------------------------------------------------------
def test_load_env_file_ignores_missing_file(tmp_path):
    load_env_file(tmp_path / "does_not_exist.env")

