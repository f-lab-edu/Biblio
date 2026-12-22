import tempfile
from pathlib import Path

import pytest

import pilot_paths as paths


@pytest.fixture
def artifacts(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "REPO", tmp_path)
    monkeypatch.chdir(tmp_path)
    root = tmp_path / paths.BASE
    root.mkdir(parents=True)
    return root


def test_new_run(artifacts):
    relative = paths.BASE / "reference-pilot" / "20261221-125"
    assert paths.artifact_path(relative) == relative
    assert (
        paths.artifact_path(relative.absolute())
        == artifacts / "reference-pilot/20261221-125"
    )


@pytest.mark.parametrize("name", ["../escape", "/outside", "..", "a/b", "a\\b", ""])
def test_reject_invalid_ids(name):
    with pytest.raises(ValueError):
        paths.component(name)


def test_reject_escape(artifacts):
    for path in (artifacts, artifacts.parent, artifacts / "../escape"):
        with pytest.raises(ValueError):
            paths.artifact_path(path)


def test_reject_symlink(artifacts):
    link = artifacts / "linked"
    link.symlink_to(artifacts.parent, target_is_directory=True)
    with pytest.raises(ValueError):
        paths.artifact_path(link / "output")
    with pytest.raises(ValueError):
        paths.descendant(artifacts, "linked/input.json")


def test_private_output():
    with tempfile.TemporaryDirectory(prefix="tmp.") as directory:
        output = Path(directory) / "comparison.json"
        assert paths.output_path(output) == output
        output.parent.chmod(0o755)
        with pytest.raises(ValueError):
            paths.output_path(output)
