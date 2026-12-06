"""Server-owned identity and department scope for the regional pilot."""

import hashlib
import json
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class QueryAccess:
    owner_id: str
    department_id: str
    department_name: str
    region_ids: tuple[str, ...]
    display_name: str
    role: Literal["analyst", "admin"]

    @property
    def scope_key(self) -> str:
        scope = json.dumps([self.department_id, sorted(self.region_ids)])
        return hashlib.sha256(scope.encode()).hexdigest()


def history_owner(access: QueryAccess | None) -> dict[str, str | None]:
    return {
        "owner_id": access.owner_id if access else None,
        "department_id": access.department_id if access else None,
        "scope_key": access.scope_key if access else None,
    }
