"""
Optional stateful mode: persist created items across requests.

When SemblanceAPI(stateful=True), POST endpoints store created instances
and GET list endpoints return stored instances. State is process-local.
"""

import uuid
from inspect import signature
from threading import RLock

from pydantic import BaseModel

_VALIDATE_BY_NAME = "by_name" in signature(BaseModel.model_validate).parameters


def _ids_match(stored: object, requested: object) -> bool:
    """Path params are strings; generated ids may be int/UUID."""
    if stored is None or requested is None:
        return False
    return stored == requested or str(stored) == str(requested)


class StatefulStore:
    """In-memory store for created instances, keyed by path."""

    def __init__(self) -> None:
        self._store: dict[str, list[BaseModel]] = {}
        self.lock = RLock()

    @staticmethod
    def with_id(instance: BaseModel, field: str, value: object) -> BaseModel:
        model = type(instance)
        data = {name: getattr(instance, name) for name in model.model_fields}
        data.update(instance.model_extra or {})
        data[field] = value
        if _VALIDATE_BY_NAME:
            return model.model_validate(data, by_name=True, by_alias=False)
        input_names = {
            name: info.validation_alias
            for name, info in model.model_fields.items()
            if isinstance(info.validation_alias, str)
        }
        return model.model_validate(
            {input_names.get(name, name): item for name, item in data.items()}
        )

    def prepare(self, instance: BaseModel, id_field: str = "id") -> BaseModel:
        if id_field in type(instance).model_fields and getattr(instance, id_field) in (
            None,
            "",
        ):
            return self.with_id(instance, id_field, str(uuid.uuid4()))
        return instance

    def append(self, path: str, instance: BaseModel) -> None:
        with self.lock:
            self._store.setdefault(path, []).append(instance)

    def add(self, path: str, instance: BaseModel) -> BaseModel:
        """Add an instance to the store. Ensure its id field when present."""
        instance = self.prepare(instance)
        self.append(path, instance)
        return instance

    def get_all(self, path: str) -> list[BaseModel]:
        """Return all stored instances for path."""
        with self.lock:
            return list(self._store.get(path, []))

    def get_by_id(
        self,
        collection_path: str,
        id_value: object,
        id_field: str = "id",
        *,
        exclude: BaseModel | None = None,
    ) -> BaseModel | None:
        """Find item in collection whose id_field equals id_value. Return None if not found."""
        with self.lock:
            items = self._store.get(collection_path, [])
            for item in items:
                if item is not exclude and _ids_match(
                    getattr(item, id_field, None), id_value
                ):
                    return item
            return None

    def update(
        self,
        collection_path: str,
        id_value: object,
        instance: BaseModel,
        id_field: str = "id",
    ) -> BaseModel | None:
        """Replace item with matching id with instance. Return updated instance or None."""
        with self.lock:
            if collection_path not in self._store:
                return None
            items = self._store[collection_path]
            for i, item in enumerate(items):
                if _ids_match(getattr(item, id_field, None), id_value):
                    items[i] = instance
                    return instance
            return None

    def remove(
        self, collection_path: str, id_value: object, id_field: str = "id"
    ) -> bool:
        """Remove item with matching id. Return True if found and removed."""
        with self.lock:
            if collection_path not in self._store:
                return False
            items = self._store[collection_path]
            for i, item in enumerate(items):
                if _ids_match(getattr(item, id_field, None), id_value):
                    items.pop(i)
                    return True
            return False

    def clear(self, path: str | None = None) -> None:
        """Clear store for path, or all paths if path is None."""
        with self.lock:
            if path is None:
                self._store.clear()
            elif path in self._store:
                del self._store[path]
