import tomllib
from pathlib import Path

from src.core.config import cfg
from src.core.service_clients.exc import RegistryInvalidError

type Grants = dict[str, frozenset[str]]


def load_registry(path: Path | None = None) -> dict[str, Grants]:
    """Клиент → audience → scopes из реестра.

    Raises:
        RegistryInvalidError: файла нет или он составлен не по формату.
    """
    registry_path = path or cfg.service_clients.registry_file
    try:
        raw = tomllib.loads(registry_path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RegistryInvalidError({"path": str(registry_path)}) from exc
    clients = raw.get("clients")
    if not isinstance(clients, dict):
        raise RegistryInvalidError({"path": str(registry_path), "reason": "no [clients.*] tables"})
    registry: dict[str, Grants] = {}
    for client_id, audiences in clients.items():
        if not isinstance(audiences, dict) or not all(
            isinstance(scopes, list) and all(isinstance(s, str) for s in scopes)
            for scopes in audiences.values()
        ):
            raise RegistryInvalidError({"path": str(registry_path), "client_id": client_id})
        registry[client_id] = {aud: frozenset(scopes) for aud, scopes in audiences.items()}
    return registry
