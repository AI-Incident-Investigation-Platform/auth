from src.core.cache.client import CacheClient

# Обратная совместимость: все операции и перевод ошибок теперь в клиенте.
CacheService = CacheClient
