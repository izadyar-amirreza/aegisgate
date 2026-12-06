import json
from collections.abc import Awaitable
from typing import Protocol

from cryptography.fernet import Fernet, InvalidToken


class AsyncRedisClient(Protocol):
    def set(self, name: str, value: bytes, ex: int | None = None) -> Awaitable[object]: ...
    def get(self, name: str) -> Awaitable[bytes | str | None]: ...
    def delete(self, *names: str) -> Awaitable[object]: ...


class PIIVault(Protocol):
    async def save_mapping(self, request_id: str, mapping: dict[str, str]) -> None: ...
    async def get_mapping(self, request_id: str) -> dict[str, str]: ...
    async def delete_mapping(self, request_id: str) -> None: ...


class _FernetCipherMixin:
    def __init__(self, encryption_key: str) -> None:
        self._fernet = Fernet(encryption_key.encode("ascii"))

    def _encrypt(self, mapping: dict[str, str]) -> bytes:
        payload = json.dumps(mapping, ensure_ascii=False).encode("utf-8")
        return self._fernet.encrypt(payload)

    def _decrypt(self, token: bytes) -> dict[str, str]:
        try:
            raw = self._fernet.decrypt(token)
        except InvalidToken as exc:
            raise ValueError("Failed to decrypt PII vault entry") from exc
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Corrupted PII vault payload")
        return {str(k): str(v) for k, v in data.items()}


class InMemoryPIIVault(_FernetCipherMixin):
    def __init__(self, encryption_key: str) -> None:
        super().__init__(encryption_key)
        self._store: dict[str, bytes] = {}

    async def save_mapping(self, request_id: str, mapping: dict[str, str]) -> None:
        self._store[request_id] = self._encrypt(mapping)

    async def get_mapping(self, request_id: str) -> dict[str, str]:
        token = self._store.get(request_id)
        if token is None:
            return {}
        return self._decrypt(token)

    async def delete_mapping(self, request_id: str) -> None:
        self._store.pop(request_id, None)


class RedisPIIVault(_FernetCipherMixin):
    def __init__(
        self,
        redis_client: AsyncRedisClient,
        encryption_key: str,
        ttl_seconds: int = 300,
    ) -> None:
        super().__init__(encryption_key)
        self._redis = redis_client
        self._ttl_seconds = ttl_seconds

    def _key(self, request_id: str) -> str:
        return f"aegisgate:pii:{request_id}"

    async def save_mapping(self, request_id: str, mapping: dict[str, str]) -> None:
        encrypted = self._encrypt(mapping)
        await self._redis.set(self._key(request_id), encrypted, ex=self._ttl_seconds)

    async def get_mapping(self, request_id: str) -> dict[str, str]:
        token = await self._redis.get(self._key(request_id))
        if token is None:
            return {}
        token_bytes = token.encode("utf-8") if isinstance(token, str) else token
        return self._decrypt(token_bytes)

    async def delete_mapping(self, request_id: str) -> None:
        await self._redis.delete(self._key(request_id))