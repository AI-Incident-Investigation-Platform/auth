from src.core.errors import CoreError


class RegistryInvalidError(CoreError):
    code = "service_clients.registry_invalid"
    message = "Реестр service_clients.toml не прочитан или составлен неверно"


class ClientNotRegisteredError(CoreError):
    code = "service_clients.not_registered"
    message = "Клиента нет в реестре service_clients.toml"


class ClientSecretExistsError(CoreError):
    code = "service_clients.secret_exists"
    message = "Секрет клиенту уже выдан; новый — только ротацией"
