from dataclasses import dataclass, field
from datetime import timedelta

from src.core.ports import PresignedUpload, StoredObject
from tests.fakes.clock import FrozenClock


@dataclass
class InMemoryObjectStorage:
    clock: FrozenClock
    objects: dict[str, bytes] = field(default_factory=dict)
    infected: set[str] = field(default_factory=set)
    deleted: list[str] = field(default_factory=list)

    def put(self, key: str, data: bytes) -> None:
        """What the browser's PUT to the presigned URL would have done."""
        self.objects[key] = data

    async def presign_upload(
        self, *, key: str, content_type: str, size_bytes: int, expires_in: timedelta
    ) -> PresignedUpload:
        return PresignedUpload(
            url=f"https://storage.test/{key}",
            headers={"Content-Type": content_type, "Content-Length": str(size_bytes)},
            expires_at=self.clock.now() + expires_in,
        )

    async def describe(self, key: str) -> StoredObject | None:
        data = self.objects.get(key)
        return None if data is None else StoredObject(size_bytes=len(data), head=data[:16])

    async def scan(self, key: str) -> bool:
        return key not in self.infected

    async def read(self, key: str, *, max_bytes: int) -> bytes | None:
        data = self.objects.get(key)
        return None if data is None else data[:max_bytes]

    async def write(self, key: str, data: bytes, *, content_type: str) -> None:
        self.objects[key] = data

    async def delete(self, key: str) -> None:
        self.objects.pop(key, None)
        self.deleted.append(key)

    async def delete_prefix(self, prefix: str) -> None:
        for key in [key for key in self.objects if key.startswith(prefix)]:
            await self.delete(key)

    def url_for(self, key: str) -> str | None:
        return f"https://cdn.test/{key}"
