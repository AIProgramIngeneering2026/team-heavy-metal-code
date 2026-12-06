"""Registry behavior independent of particular Tool implementations."""

import pytest

from core.registry import DuplicateToolError, Registry, UnknownOperationError


class StubTool:
    def __init__(self, name: str) -> None:
        self.name = name
        self.calls = []

    def execute(self, call):
        self.calls.append(call)
        return call


def test_registry_get_with_registered_name_returns_same_instance():
    # Arrange
    registry = Registry()
    tool = StubTool("sample")
    registry.register(tool)

    # Act
    first = registry.get("sample")
    second = registry.get("sample")

    # Assert
    assert first is tool
    assert second is tool
    assert tool.calls == []


def test_registry_get_with_new_tool_supports_common_interface():
    # Arrange
    registry = Registry()
    tools = [StubTool("first"), StubTool("new_plugin")]

    for tool in tools:
        registry.register(tool)

    call = object()

    # Act
    results = [
        registry.get(tool.name).execute(call)
        for tool in tools
    ]

    # Assert
    assert len(results) == len(tools)
    assert all(result is call for result in results)

    for tool in tools:
        assert tool.calls == [call]


def test_registry_get_with_unknown_name_raises_structured_error():
    registry = Registry()

    with pytest.raises(UnknownOperationError) as caught:
        registry.get("missing")

    assert caught.value.code == "unknown_operation"
    assert caught.value.operation == "missing"
    assert caught.value.details == {"operation": "missing"}


def test_registry_get_with_unknown_name_preserves_registered_tools():
    registry = Registry()
    tool = StubTool("existing")
    registry.register(tool)

    with pytest.raises(UnknownOperationError):
        registry.get("missing")

    assert registry.get("existing") is tool
    with pytest.raises(UnknownOperationError):
        registry.get("missing")


def test_registry_register_with_duplicate_name_preserves_original_tool():
    # Arrange
    registry = Registry()
    original = StubTool("same")
    replacement = StubTool("same")
    registry.register(original)

    # Act
    with pytest.raises(DuplicateToolError) as caught:
        registry.register(replacement)

    # Assert
    assert caught.value.code == "duplicate_tool"
    assert caught.value.operation == "same"
    assert caught.value.details == {"operation": "same"}
    assert registry.get("same") is original
    assert original.calls == []
    assert replacement.calls == []


def test_registry_get_from_separate_registry_rejects_unknown_tool():
    first = Registry()
    second = Registry()
    first.register(StubTool("local"))

    with pytest.raises(UnknownOperationError):
        second.get("local")


def test_registry_get_with_different_case_rejects_name():
    registry = Registry()
    registry.register(StubTool("case_sensitive"))

    with pytest.raises(UnknownOperationError):
        registry.get("CASE_SENSITIVE")


@pytest.mark.parametrize(
    "name",
    ["", " ", "\t", None, 42],
    ids=["empty", "spaces", "tab", "none", "integer"],
)
def test_registry_register_with_invalid_name_preserves_registry(name):
    # Arrange
    registry = Registry()
    existing = StubTool("existing")
    invalid = StubTool(name)
    registry.register(existing)

    # Act
    with pytest.raises(ValueError, match="non-empty string"):
        registry.register(invalid)

    # Assert
    assert registry.get("existing") is existing
    assert invalid.calls == []

    with pytest.raises(UnknownOperationError):
        registry.get(name)


def test_registry_register_without_callable_execute_rejects_tool():
    class InvalidTool:
        name = "invalid"
        execute = None

    registry = Registry()

    with pytest.raises(TypeError, match="execute"):
        registry.register(InvalidTool())
    with pytest.raises(UnknownOperationError):
        registry.get("invalid")


def test_registry_get_profile_with_registered_tools_preserves_order():
    registry = Registry()
    files = StubTool("required_files")
    sections = StubTool("readme_sections")
    registry.register(sections)
    registry.register(files)
    registry.register_profile(
        "basic",
        [(files.name, {"files": ["README.md"]}), (sections.name, {"sections": ["Title"]})],
    )

    tools = registry.get_tools_for_profile("basic")

    assert len(tools) == 2
    assert tools[0][0] is files
    assert tools[1][0] is sections
    assert tools[0][1] == {"files": ["README.md"]}
    assert tools[1][1] == {"sections": ["Title"]}
    assert files.calls == sections.calls == []


def test_registry_lookup_with_unknown_profile_raises_unknown_operation():
    # Arrange
    registry = Registry()
    tool = StubTool("basic")
    registry.register(tool)

    # Act
    with pytest.raises(UnknownOperationError) as caught:
        registry.get_tools_for_profile("basic")

    # Assert
    assert caught.value.code == "unknown_operation"
    assert caught.value.operation == "basic"
    assert caught.value.details == {"operation": "basic"}
    assert registry.get("basic") is tool
    assert tool.calls == []


def test_registry_get_with_profile_name_rejects_lookup():
    registry = Registry()
    registry.register(StubTool("sample"))
    registry.register_profile("profile", [("sample", {})])

    with pytest.raises(UnknownOperationError):
        registry.get("profile")


def test_registry_profile_when_external_data_changes_preserves_configuration():
    registry = Registry()
    tool = StubTool("sample")
    registry.register(tool)
    params = {"options": {"paths": ["README.md"]}}
    entries = [(tool.name, params)]
    registry.register_profile("profile", entries)

    params["options"]["paths"].append("from-input.md")
    entries.clear()
    returned = registry.get_tools_for_profile("profile")
    returned[0][1]["options"]["paths"].append("from-output.md")
    returned.clear()

    assert registry.get_tools_for_profile("profile") == [
        (tool, {"options": {"paths": ["README.md"]}})
    ]


def test_registry_register_profile_with_unknown_tool_is_atomic():
    registry = Registry()
    tool = StubTool("sample")
    registry.register(tool)

    with pytest.raises(UnknownOperationError) as caught:
        registry.register_profile("profile", [("sample", {}), ("missing", {})])

    assert caught.value.operation == "missing"
    with pytest.raises(UnknownOperationError):
        registry.get_tools_for_profile("profile")
    registry.register_profile("profile", [("sample", {})])
    assert registry.get_tools_for_profile("profile") == [(tool, {})]


def test_registry_register_profile_when_copy_fails_is_atomic():
    copied_values = []

    class CopyProbe:
        def __init__(self, name, fail=False):
            self.name = name
            self.fail = fail

        def __deepcopy__(self, memo):
            copied_values.append(self.name)
            if self.fail:
                raise RuntimeError("Cannot copy second entry")
            return self.name

    registry = Registry()
    first = StubTool("first")
    second = StubTool("second")
    registry.register(first)
    registry.register(second)

    with pytest.raises(RuntimeError, match="Cannot copy second entry"):
        registry.register_profile(
            "profile",
            [
                (first.name, {"value": CopyProbe("first")}),
                (second.name, {"value": CopyProbe("second", fail=True)}),
            ],
        )

    assert copied_values == ["first", "second"]
    with pytest.raises(UnknownOperationError):
        registry.get_tools_for_profile("profile")
    assert registry.get(first.name) is first
    assert registry.get(second.name) is second

    registry.register_profile(
        "profile", [(first.name, {"value": 1}), (second.name, {"value": 2})]
    )
    assert registry.get_tools_for_profile("profile") == [
        (first, {"value": 1}), (second, {"value": 2})
    ]


def test_registry_register_profile_with_duplicate_name_preserves_configuration():
    registry = Registry()
    first = StubTool("first")
    second = StubTool("second")
    registry.register(first)
    registry.register(second)
    registry.register_profile("profile", [(first.name, {"value": 1})])

    with pytest.raises(ValueError, match="already registered"):
        registry.register_profile("profile", [(second.name, {"value": 2})])

    assert registry.get_tools_for_profile("profile") == [(first, {"value": 1})]


@pytest.mark.parametrize(
    "entries",
    [
        [],
        [("sample", {}), ("sample", {})],
        [("", {})],
        [(None, {})],
        [(" ", {})],
        [(42, {})],
        [("sample", {}), ("", {})],
    ],
    ids=[
        "empty_profile",
        "duplicate_tool",
        "empty_tool_name",
        "none_tool_name",
        "whitespace_tool_name",
        "integer_tool_name",
        "invalid_second_tool",
    ],
)
def test_registry_register_profile_with_invalid_selection_rejects_profile(entries):
    # Arrange
    registry = Registry()
    tool = StubTool("sample")
    registry.register(tool)

    # Act
    with pytest.raises(ValueError):
        registry.register_profile("profile", entries)

    # Assert
    with pytest.raises(UnknownOperationError):
        registry.get_tools_for_profile("profile")

    assert registry.get("sample") is tool
    assert tool.calls == []


@pytest.mark.parametrize(
    "entries",
    [
        "sample",
        None,
        {"sample"},
        ["sample"],
        [("sample",)],
        [("sample", [])],
        [("sample", {1: "value"})],
        [("sample", {}), ("second", [])],
        [("sample", {}), ("second", {1: "value"})],
    ],
    ids=[
        "string",
        "none",
        "unordered_set",
        "invalid_entry",
        "incomplete_tuple",
        "non_mapping_params",
        "non_string_key",
        "invalid_second_params",
        "invalid_second_key",
    ],
)
def test_registry_register_profile_with_malformed_entries_is_atomic(entries):
    # Arrange
    registry = Registry()
    sample = StubTool("sample")
    second = StubTool("second")

    registry.register(sample)
    registry.register(second)
    registry.register_profile("existing", [("sample", {"value": 1})])

    # Act
    with pytest.raises(TypeError):
        registry.register_profile("profile", entries)

    # Assert
    with pytest.raises(UnknownOperationError):
        registry.get_tools_for_profile("profile")

    assert registry.get_tools_for_profile("existing") == [
        (sample, {"value": 1}),
    ]
    assert registry.get("sample") is sample
    assert registry.get("second") is second
    assert sample.calls == second.calls == []


@pytest.mark.parametrize(
    "name",
    ["", " ", "\t\n", None, 42],
    ids=["empty", "spaces", "whitespace", "none", "integer"],
)
def test_registry_register_profile_with_invalid_name_preserves_registry(name):
    # Arrange
    registry = Registry()
    tool = StubTool("sample")
    registry.register(tool)
    registry.register_profile("existing", [("sample", {})])

    # Act
    with pytest.raises(ValueError, match="Profile name"):
        registry.register_profile(name, [("sample", {})])

    # Assert
    with pytest.raises(UnknownOperationError):
        registry.get_tools_for_profile(name)

    assert registry.get_tools_for_profile("existing") == [(tool, {})]
    assert registry.get("sample") is tool
    assert tool.calls == []


def test_registry_get_profile_from_separate_registry_rejects_lookup():
    first = Registry()
    second = Registry()
    first.register(StubTool("sample"))
    first.register_profile("basic", [("sample", {})])

    with pytest.raises(UnknownOperationError):
        second.get_tools_for_profile("basic")


def test_registry_get_profiles_with_shared_tool_preserves_independent_parameters():
    registry = Registry()
    tool = StubTool("sample")
    registry.register(tool)
    registry.register_profile("first", [(tool.name, {"paths": ["A"]})])
    registry.register_profile("second", [(tool.name, {"paths": ["B"]})])

    first_tool, first_params = registry.get_tools_for_profile("first")[0]
    second_tool, second_params = registry.get_tools_for_profile("second")[0]
    first_params["paths"].clear()

    assert first_tool is second_tool is tool
    assert second_params == {"paths": ["B"]}
    assert registry.get_tools_for_profile("first")[0][1] == {"paths": ["A"]}


def test_registry_register_profile_with_tool_specific_params_defers_validation():
    registry = Registry()
    tool = StubTool("sample")
    registry.register(tool)
    registry.register_profile("profile", [(tool.name, {"required_paths": []})])

    assert registry.get_tools_for_profile("profile") == [
        (tool, {"required_paths": []})
    ]
