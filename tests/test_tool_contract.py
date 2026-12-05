
import pytest
from typing import MutableMapping, cast

from core.tool_contract import RepositorySnapshot



def test_snapshot_text_files_when_modified_rejects_assignment():
    # Arrange
    snapshot = RepositorySnapshot(
        repository_url="https://github.com/example/project",
        commit_sha="abc123",
        paths=("README.md",),
        text_files={"README.md": "# Проект"},
    )

    mutable_view = cast(
        MutableMapping[str, str],
        snapshot.text_files,
    )

    # Act
    with pytest.raises(TypeError):
        mutable_view["README.md"] = "# Изменённый проект"

    # Assert
    assert snapshot.text_files["README.md"] == "# Проект"



def test_snapshot_when_source_dictionary_changes_preserves_content():
    # Arrange
    original_files = {"README.md": "# Проект"}

    snapshot = RepositorySnapshot(
        repository_url="https://github.com/example/project",
        commit_sha="abc123",
        paths=("README.md",),
        text_files=original_files,
    )

    # Act
    original_files["README.md"] = "# Изменённый проект"

    # Assert
    assert snapshot.text_files["README.md"] == "# Проект"
