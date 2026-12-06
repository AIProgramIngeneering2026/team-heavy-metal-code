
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


@pytest.mark.parametrize(
    "field, value",
    [
        ("repository_url", "https://github.com/example/other"),
        ("commit_sha", "def456"),
        ("paths", ("other.md",)),
        ("text_files", {"README.md": "# Изменённый проект"}),
    ],
    ids=["repository_url", "commit_sha", "paths", "text_files"],
)
def test_snapshot_when_field_reassigned_preserves_original_data(
    field, value,
):
    # Arrange
    snapshot = RepositorySnapshot(
        repository_url="https://github.com/example/project",
        commit_sha="abc123",
        paths=("README.md",),
        text_files={"README.md": "# Проект"},
    )

    # Act
    with pytest.raises(AttributeError):
        setattr(snapshot, field, value)

    # Assert
    assert snapshot.repository_url == (
        "https://github.com/example/project"
    )
    assert snapshot.commit_sha == "abc123"
    assert snapshot.paths == ("README.md",)
    assert dict(snapshot.text_files) == {
        "README.md": "# Проект"
    }
