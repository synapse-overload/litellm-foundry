"""The models this project deploys, as pinned in ``foundry-models.json``.

The file is the one place that names them: Bicep deploys from it, the capacity
preflight checks it, and clients are told what its models can do. A profile kept
anywhere else would have to repeat the names, and could miss them unnoticed.
"""

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING or __package__:
    from . import paths
else:
    # Run directly from the package directory, without the package.
    import paths


def pinned_models() -> list[dict[str, Any]]:
    """Return every pinned model, in the order of the file."""
    models: list[dict[str, Any]] = json.loads(paths.MODELS.read_text(encoding="utf-8"))
    return models


def pinned_model(name: str) -> dict[str, Any] | None:
    """Return the pinned model with this Azure name, whatever its alias."""
    wanted = name.casefold()
    return next(
        (model for model in pinned_models() if model["name"].casefold() == wanted), None
    )
