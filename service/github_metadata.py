"""Validation of GitHub repository metadata used during resolution."""


def validate_metadata(metadata: object) -> None:
    """Raise ValueError when repository metadata violates the contract."""
    if not isinstance(metadata, dict):
        raise ValueError("GitHub repository metadata must be a JSON object")

    if not isinstance(metadata.get("private"), bool):
        raise ValueError("GitHub metadata field 'private' must be a boolean")

    default_branch = metadata.get("default_branch")

    if not isinstance(default_branch, str) or not default_branch.strip():
        raise ValueError(
            "GitHub metadata field 'default_branch' must be a non-empty string"
        )
