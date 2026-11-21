import pytest

from src.core.service_clients.registry import load_registry


@pytest.mark.case(id="SERVICE-CLIENTS-001")
def test_registry_file_is_valid() -> None:
    registry = load_registry()

    assert "projects.acl.read" in registry["incidents"]["projects"]
    assert all(grants and all(grants.values()) for grants in registry.values())
