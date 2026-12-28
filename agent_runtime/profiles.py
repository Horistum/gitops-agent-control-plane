"""Read the owner-selected adapter and Podman image without resolving credentials."""
from control_plane_core.schema import SchemaValidationError, validate_instance

from .contracts import POLICY_SCHEMA
from .credentials import validate_provider_credentials
from .io import Closed, read_json


def read_provider_profile(path):
    """Import provider settings only. Validate the final policy and goal separately."""
    profile = read_json(path)
    if not isinstance(profile, dict) or not isinstance(profile.get("reasoning"), dict):
        raise Closed("The provider profile must include a reasoning object.")
    reasoning = profile["reasoning"]
    try:
        validate_instance(reasoning, POLICY_SCHEMA["properties"]["reasoning"])
    except SchemaValidationError:
        # A malformed profile can contain an accidental literal credential.
        raise Closed("Invalid reasoning configuration. Check the provider schema and credential references.") from None
    validate_provider_credentials(reasoning)
    if reasoning["kind"] == "command" and reasoning.get("protocol") == 2 and not reasoning["model"].strip():
        raise Closed("Set reasoning.model to the model selected for the v2 command adapter.")
    execution = profile.get("execution")
    if not isinstance(execution, dict) or execution.get("kind") != "podman":
        raise Closed("A new provider run requires rootless Podman execution.")
    image = execution.get("image")
    if not isinstance(image, str) or image.startswith("-") or image.endswith("@sha256:" + "0" * 64):
        raise Closed("Set execution.image to the repository digest of a prepared Podman image.")
    return reasoning, image
