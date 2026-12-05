
import pytest


from core.readme_sections import ReadmeSectionsTool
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
        paths=("README.md", "CONTRIBUTING.md"),
        text_files={
            "README.md": (
                "# Описание проекта\n"
                "\n"
                "## Запуск\n"
                "\n"
                "### Тестирование\n"
                "\n"
                "Установка упоминается только в тексте.\n"
                "\n"
                "```python\n"
                "## Скрытый раздел\n"
                "```\n"
            )
        },
    )


def test_readme_sections_execute_with_existing_sections_returns_successful_checks(snapshot):
    # Arrange
    call = ToolCall(
        snapshot=snapshot,
        params={
            "readme_path": "README.md",
            "required_sections": [
                "Описание проекта",
                "Запуск",
                "Тестирование",
            ],
        },
    )

    # Act
    result = ReadmeSectionsTool().execute(call)

    # Assert
    assert isinstance(result, ToolResult)
    assert result.tool == "readme_sections"
    assert [item.status for item in result.results] == [
        True, True, True
    ]
    assert [item.check_name for item in result.results] == [
        "section:README.md:Описание проекта",
        "section:README.md:Запуск",
        "section:README.md:Тестирование",
    ]
    assert all(item.details for item in result.results)


def test_readme_sections_execute_with_missing_section_returns_failed_check(snapshot):
    call = ToolCall(
        snapshot=snapshot,
        params={
            "readme_path": "README.md",
            "required_sections": ["Запуск", "Развёртывание"],
        },
    )

    result = ReadmeSectionsTool().execute(call)

    assert isinstance(result, ToolResult)
    assert [item.status for item in result.results] == [
        True, False
    ]


def test_readme_sections_execute_with_paragraph_text_returns_failed_check(snapshot):
    call = ToolCall(
        snapshot=snapshot,
        params={
            "readme_path": "README.md",
            "required_sections": ["Установка"],
        },
    )

    result = ReadmeSectionsTool().execute(call)

    assert isinstance(result, ToolResult)
    assert result.results[0].status is False


def test_readme_sections_execute_with_heading_in_code_block_ignores_heading(snapshot):
    call = ToolCall(
        snapshot=snapshot,
        params={
            "readme_path": "README.md",
            "required_sections": ["Скрытый раздел"],
        },
    )

    result = ReadmeSectionsTool().execute(call)

    assert isinstance(result, ToolResult)
    assert result.results[0].status is False


def test_readme_sections_execute_with_different_case_returns_failed_check(snapshot):
    call = ToolCall(
        snapshot=snapshot,
        params={
            "readme_path": "README.md",
            "required_sections": ["запуск"],
        },
    )

    result = ReadmeSectionsTool().execute(call)

    assert isinstance(result, ToolResult)
    assert result.results[0].status is False


def test_readme_sections_execute_with_padded_section_name_normalizes_name(snapshot):
    call = ToolCall(
        snapshot=snapshot,
        params={
            "readme_path": "README.md",
            "required_sections": ["  Запуск  "],
        },
    )

    result = ReadmeSectionsTool().execute(call)

    assert isinstance(result, ToolResult)
    assert result.results[0].status is True
    assert result.results[0].check_name == (
        "section:README.md:Запуск"
    )


def test_readme_sections_execute_without_readme_returns_all_failed_checks():
    snapshot = RepositorySnapshot(
        repository_url="https://github.com/example/project",
        commit_sha="abc123",
        paths=("CONTRIBUTING.md",),
        text_files={},
    )

    call = ToolCall(
        snapshot=snapshot,
        params={
            "readme_path": "README.md",
            "required_sections": [
                "Описание проекта",
                "Запуск",
                "Тестирование",
            ],
        },
    )

    result = ReadmeSectionsTool().execute(call)

    assert isinstance(result, ToolResult)
    assert len(result.results) == 3
    assert all(not item.status for item in result.results)


@pytest.mark.parametrize(
    "text_files",
    [
        {},
        {"README.md": None},
    ],
    ids=["missing_content", "invalid_content_type"],
)
def test_readme_sections_execute_with_incomplete_snapshot_returns_error(
    text_files,
):
    # Arrange
    snapshot = RepositorySnapshot(
        repository_url="https://github.com/example/project",
        commit_sha="abc123",
        paths=("README.md",),
        text_files=text_files,
    )

    call = ToolCall(
        snapshot=snapshot,
        params={
            "readme_path": "README.md",
            "required_sections": ["Запуск"],
        },
    )

    # Act
    result = ReadmeSectionsTool().execute(call)

    # Assert
    assert isinstance(result, ToolError)
    assert result.code == "snapshot_incomplete"
    assert result.details == {"path": "README.md"}
    assert isinstance(result.message, str)
    assert result.message.strip()


@pytest.mark.parametrize(
    "readme_path",
    [
        "../README.md",
        123,
        "C:/README.md",
        "",
        " README.md ",
        "docs\\README.md",
        "/README.md",
        "docs//README.md",
        "docs/./README.md",
        "docs/../README.md",
        "docs/",
    ],
    ids=[
        "parent_directory",
        "integer",
        "windows_absolute_path",
        "empty_path",
        "outer_spaces",
        "backslash",
        "absolute_path",
        "double_separator",
        "current_directory_segment",
        "parent_directory_segment",
        "trailing_separator",
    ],
)
def test_readme_sections_execute_with_invalid_path_returns_error(
    snapshot, readme_path,
):
    # Arrange
    call = ToolCall(
        snapshot=snapshot,
        params={
            "readme_path": readme_path,
            "required_sections": ["Запуск"],
        },
    )

    # Act
    result = ReadmeSectionsTool().execute(call)

    # Assert
    assert isinstance(result, ToolError)
    assert result.code == "invalid_tool_parameters"
    assert result.details == {"field": "params.readme_path"}
    assert isinstance(result.message, str)
    assert result.message.strip()


@pytest.mark.parametrize(
    "sections, expected_field",
    [
        ([], "params.required_sections"),
        ("Запуск", "params.required_sections"),
        (None, "params.required_sections"),
        (["Запуск", "Запуск"], "params.required_sections[1]"),
        ([123], "params.required_sections[0]"),
        ([""], "params.required_sections[0]"),
        ([" \t "], "params.required_sections[0]"),
        (["Запуск", " Запуск "], "params.required_sections[1]"),
        (["Запуск", None], "params.required_sections[1]"),
    ],
    ids=[
        "empty_list",
        "wrong_list_type",
        "none",
        "duplicate_section",
        "integer_section",
        "empty_section",
        "whitespace_section",
        "duplicate_after_trimming",
        "invalid_second_section",
    ],
)
def test_readme_sections_execute_with_invalid_sections_returns_error(
    snapshot, sections, expected_field,
):
    # Arrange
    call = ToolCall(
        snapshot=snapshot,
        params={
            "readme_path": "README.md",
            "required_sections": sections,
        },
    )

    # Act
    result = ReadmeSectionsTool().execute(call)

    # Assert
    assert isinstance(result, ToolError)
    assert result.code == "invalid_tool_parameters"
    assert result.details == {"field": expected_field}
    assert isinstance(result.message, str)
    assert result.message.strip()


@pytest.mark.parametrize(
    "params, expected_field",
    [
        (
            {"required_sections": ["Запуск"]},
            "params.readme_path",
        ),
        (
            {"readme_path": "README.md"},
            "params.required_sections",
        ),
    ],
    ids=["missing_readme_path", "missing_required_sections"],
)
def test_readme_sections_execute_with_missing_field_returns_error(
    snapshot, params, expected_field,
):
    # Arrange
    call = ToolCall(
        snapshot=snapshot,
        params=params,
    )

    # Act
    result = ReadmeSectionsTool().execute(call)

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
def test_readme_sections_execute_with_invalid_params_type_returns_error(snapshot, invalid_params):
    # Arrange
    # Намеренно передаём некорректный тип для проверки валидации.
    # noinspection PyTypeChecker
    call = ToolCall(
        snapshot=snapshot,
        params=invalid_params,
    )


    # Act
    result = ReadmeSectionsTool().execute(call)

    # Assert
    assert isinstance(result, ToolError)
    assert result.code == "invalid_tool_parameters"
    assert result.details is not None
    assert result.details["field"] == "params"
    assert result.message

def test_readme_sections_execute_with_heading_in_html_comment_ignores_heading():
    # Arrange
    snapshot = RepositorySnapshot(
        repository_url="https://github.com/example/project",
        commit_sha="abc123",
        paths=("README.md",),
        text_files={
            "README.md": (
                "# Проект\n"
                "<!--\n"
                "## Запуск\n"
                "-->\n"
                "## Тестирование\n"
            )
        },
    )

    call = ToolCall(
        snapshot=snapshot,
        params={
            "readme_path": "README.md",
            "required_sections": ["Запуск", "Тестирование"],
        },
    )

    # Act
    result = ReadmeSectionsTool().execute(call)

    # Assert
    assert isinstance(result, ToolResult)
    assert [item.status for item in result.results] == [
        False, True
    ]


@pytest.mark.parametrize(
    "readme_text, expected_status",
    [
        ("## Запуск <!-- комментарий -->\n", True),
        ("<!-- ## Запуск -->\n", False),
        ("~~~markdown\n## Запуск\n~~~\n", False),
    ],
)
def test_readme_sections_execute_with_markdown_comments_and_fences_filters_headings(
    readme_text, expected_status
):
    # Arrange
    snapshot = RepositorySnapshot(
        repository_url="https://github.com/example/project",
        commit_sha="abc123",
        paths=("README.md",),
        text_files={"README.md": readme_text},
    )

    call = ToolCall(
        snapshot=snapshot,
        params={
            "readme_path": "README.md",
            "required_sections": ["Запуск"],
        },
    )

    # Act
    result = ReadmeSectionsTool().execute(call)

    # Assert
    assert isinstance(result, ToolResult)
    assert result.results[0].status is expected_status


def test_readme_sections_execute_with_nested_path_uses_selected_file():
    # Arrange
    snapshot = RepositorySnapshot(
        repository_url="https://github.com/example/project",
        commit_sha="abc123",
        paths=("README.md", "docs/README.md"),
        text_files={
            "README.md": "# Запуск\n",
            "docs/README.md": (
                "# Тестирование\n"
                "# Описание проекта\n"
            ),
        },
    )

    call = ToolCall(
        snapshot=snapshot,
        params={
            "readme_path": "docs/README.md",
            "required_sections": [
                "Запуск",
                "Описание проекта",
                "Тестирование",
            ],
        },
    )

    # Act
    result = ReadmeSectionsTool().execute(call)

    # Assert
    assert isinstance(result, ToolResult)
    assert result.tool == "readme_sections"

    assert [item.check_name for item in result.results] == [
        "section:docs/README.md:Запуск",
        "section:docs/README.md:Описание проекта",
        "section:docs/README.md:Тестирование",
    ]

    assert [item.status for item in result.results] == [
        False, True, True
    ]

    assert all(
        isinstance(item.details, str) and item.details.strip()
        for item in result.results
    )
