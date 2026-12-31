"""Check fixture regeneration without downloading a snapshot or running Docker."""

from unittest.mock import Mock, patch

from it_depends.config import OutputFormat, Settings
from test.rebuild_expected_output import rebuild
from test.test_smoke import IT_DEPENDS_DIR, SmokeTest


def test_rebuild_cli_arguments() -> None:
    snapshot = Mock(spec=SmokeTest)
    snapshot.snapshot_folder = IT_DEPENDS_DIR / "test/repos/example"
    snapshot.expected_json = IT_DEPENDS_DIR / "test/repos/example.expected.json"
    with patch("test.rebuild_expected_output.get_container") as get_container:
        run = get_container.return_value.run
        run.return_value.returncode = 0
        rebuild(snapshot)

    command, *args = run.call_args.args
    assert command == "it-depends"
    settings = Settings(_cli_parse_args=args)
    assert settings.target == str(snapshot.snapshot_folder.relative_to(IT_DEPENDS_DIR))
    assert settings.output_format == OutputFormat.json
    assert settings.output_file == snapshot.expected_json.relative_to(IT_DEPENDS_DIR)
    assert settings.force
