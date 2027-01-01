from src.core.errors import IntegrationUnavailableError


class EventsUnavailableError(IntegrationUnavailableError):
    code = "events.unavailable"
    message = "Регистрация временно недоступна, запросите новый код позже"
