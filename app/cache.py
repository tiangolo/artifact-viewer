from dataclasses import dataclass
from functools import partial
from threading import Condition
from zipfile import ZipFile

from cachetools import TTLCache, cached


@dataclass
class Archive:
    file: ZipFile
    size: int


def cache_size(value: Archive | int) -> int:
    minimum = 64 * 1024  # At most 1024 entries in the 64 MiB cache.
    if isinstance(value, Archive):
        # Allow 1 KiB per member for the ZIP index.
        return max(minimum, value.size + 1024 * len(value.file.infolist()))
    return minimum


artifacts = TTLCache(maxsize=64 * 1024 * 1024, ttl=300, getsizeof=cache_size)
cached_artifact = partial(cached, cache=artifacts, condition=Condition())
