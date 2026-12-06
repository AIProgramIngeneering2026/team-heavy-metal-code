
import pytest


from core.required_files import RequiredFilesTool
from core.tool_contract import (
    RepositorySnapshot,
    ToolCall,
    ToolError,
    ToolResult,
)


@pytest.fixture
def snapshot():
    return RepositorySnapshot(
        repository_url="https://github.com/example/project",
        commit_sha="abc123",
        paths=("README.md", "CONTRIBUTING.md", "src/main.py"),
        text_files={"README.md": "# Описание проекта"},
    )


def test_required_files_execute_with_existing_paths_returns_successful_checks(snapshot):
    # Arrange
    tool = RequiredFilesTool()
    call = ToolCall(
        snapshot=snapshot,
        params={
            "required_paths": ["README.md", "CONTRIBUTING.md"]
        },
    )

    # Act
    result = tool.execute(call)

    # Assert
    assert isinstance(result, ToolResult)
    assert result.tool == "required_files"
    assert [item.check_name for item in result.results] == [
        "file:README.md",
        "file:CONTRIBUTING.md",
    ]
    assert [item.status for item in result.results] == [True, True]
    assert all(item.details for item in result.results)


def test_required_files_execute_with_missing_paths_returns_all_checks(snapshot):
    # Arrange
    tool = RequiredFilesTool()
    call = ToolCall(
        snapshot=snapshot,
        params={
            "required_paths": [
                "LICENSE",
                "src/main.py",
                "readme.md",
                "README.md",
            ]
        },
    )

    # Act
    result = tool.execute(call)

    # Assert
    assert isinstance(result, ToolResult)
    assert result.tool == "required_files"

    assert [item.check_name for item in result.results] == [
        "file:LICENSE",
        "file:src/main.py",
        "file:readme.md",
        "file:README.md",
    ]

    assert [item.status for item in result.results] == [
        False,
        True,
        False,
        True,
    ]

    assert all(
        isinstance(item.details, str) and item.details.strip()
        for item in result.results
    )


def test_required_files_execute_without_readme_returns_failed_check():
    # Arrange
    snapshot = RepositorySnapshot(
        repository_url="https://github.com/example/project",
        commit_sha="abc123",
        paths=("CONTRIBUTING.md",),
        text_files={},
    )
    call = ToolCall(
        snapshot=snapshot,
        params={"required_paths": ["README.md"]},
    )

    # Act
    result = RequiredFilesTool().execute(call)

    # Assert
    assert isinstance(result, ToolResult)
    assert result.results[0].status is False


@pytest.mark.parametrize(
    "params, expected_field",
    [
        ({}, "params.required_paths"),
        ({"required_paths": None}, "params.required_paths"),
        ({"required_paths": []}, "params.required_paths"),
        ({"required_paths": "README.md"}, "params.required_paths"),
        (
            {"required_paths": ["README.md", "README.md"]},
            "params.required_paths[1]",
        ),
        (
            {"required_paths": ["../README.md"]},
            "params.required_paths[0]",
        ),
        (
            {"required_paths": ["/README.md"]},
            "params.required_paths[0]",
        ),
        (
            {"required_paths": [""]},
            "params.required_paths[0]",
        ),
        (
            {"required_paths": [123]},
            "params.required_paths[0]",
        ),
        (
            {"required_paths": ["C:/README.md"]},
            "params.required_paths[0]",
        ),
        (
            {"required_paths": ["src\\main.py"]},
            "params.required_paths[0]",
        ),
        (
            {"required_paths": ["src//main.py"]},
            "params.required_paths[0]",
        ),
        (
            {"required_paths": ["src/./main.py"]},
            "params.required_paths[0]",
        ),
        (
            {"required_paths": ["src/../README.md"]},
            "params.required_paths[0]",
        ),
        (
            {"required_paths": ["src/"]},
            "params.required_paths[0]",
        ),
        (
            {"required_paths": ["README.md", "../LICENSE"]},
            "params.required_paths[1]",
        ),
    ],
    ids=[
        "missing_field",
        "none",
        "empty_list",
        "wrong_list_type",
        "duplicate_path",
        "parent_directory",
        "absolute_path",
        "empty_path",
        "integer_path",
        "windows_absolute_path",
        "backslash",
        "double_separator",
        "current_directory_segment",
        "parent_directory_segment",
        "trailing_separator",
        "invalid_second_path",
    ],
)
def test_required_files_execute_with_invalid_paths_returns_error(
    snapshot, params, expected_field,
):
    # Arrange
    call = ToolCall(
        snapshot=snapshot,
        params=params,
    )

    # Act
    result = RequiredFilesTool().execute(call)

    # Assert
    assert isinstance(result, ToolError)
    assert result.code == "invalid_tool_parameters"
    assert result.details == {"field": expected_field}
    assert isinstance(result.message, str)
    assert result.message.strip()



@pytest.mark.parametrize(
    "invalid_params",
    [
        None,
        [],
        "wrong_params",
    ],
)
def test_required_files_execute_with_invalid_params_type_returns_error(snapshot, invalid_params):
    # Arrange
    # Намеренно передаём некорректный тип для проверки валидации.
    # noinspection PyTypeChecker
    call = ToolCall(
        snapshot=snapshot,
        params=invalid_params,
    )

    # Act
    result = RequiredFilesTool().execute(call)

    # Assert
    assert isinstance(result, ToolError)
    assert result.code == "invalid_tool_parameters"
    assert result.details is not None
    assert result.details["field"] == "params"
    assert result.message

