import tomllib
from pathlib import Path

from src.config.config import BASE_DIR
from src.core.service_clients.exc import RegistryInvalidError

REGISTRY_PATH = BASE_DIR / "service_clients.toml"

type Grants = dict[str, frozenset[str]]


def load_registry(path: Path = REGISTRY_PATH) -> dict[str, Grants]:
    """Клиент → audience → scopes из реестра.

    Raises:
        RegistryInvalidError: файла нет или он составлен не по формату.
    """
    try:
        raw = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RegistryInvalidError({"path": str(path)}) from exc
    clients = raw.get("clients")
    if not isinstance(clients, dict):
        raise RegistryInvalidError({"path": str(path), "reason": "no [clients.*] tables"})
    registry: dict[str, Grants] = {}
    for client_id, audiences in clients.items():
        if not isinstance(audiences, dict) or not all(
            isinstance(scopes, list) and all(isinstance(s, str) for s in scopes)
            for scopes in audiences.values()
        ):
            raise RegistryInvalidError({"path": str(path), "client_id": client_id})
        registry[client_id] = {aud: frozenset(scopes) for aud, scopes in audiences.items()}
    return registry
