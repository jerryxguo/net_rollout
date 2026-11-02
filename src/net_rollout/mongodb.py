"""Where state lives: MongoDB. Outside the script, so a crash never loses our place.

Tests use an in-memory store with the same interface (`RolloutStore`).
"""

import statistics
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from pymongo import ASCENDING, AsyncMongoClient
from pymongo.errors import DuplicateKeyError

from net_rollout.source_of_truth import Device, Policy
from net_rollout.state_machine import State, check_transition


def now() -> datetime:
    """The current time in UTC, timezone-aware."""
    return datetime.now(UTC)


class RolloutStore(Protocol):
    """Storage contract consumed by Rollout and Audit.

    MongoStore below is the production implementation. Tests use MemoryStore, which
    provides the same methods without connecting to MongoDB. Type checkers verify that
    implementations match this contract; Protocol does not validate method signatures
    at runtime.
    """

    async def devices(self, names: list[str] | None = None) -> list[Device]: ...

    async def policy(self, policy_id: str) -> Policy | None: ...

    async def create_run(self, run_document: dict) -> None: ...

    async def update_run(self, run_id: str, **fields: Any) -> None: ...

    async def run(self, run_id: str) -> dict | None: ...

    async def create_device_runs(self, run_id: str, devices: list[Device]) -> None: ...

    async def get_device_runs(self, run_id: str) -> list[dict]: ...

    async def transition(
        self,
        run_id: str,
        device_name: str,
        old: State,
        new: State,
        detail: str = "",
        **fields: Any,
    ) -> bool: ...

    async def add_event(self, event_document: dict) -> None: ...

    async def acquire_lock(
        self, name: str, owner: str, ttl_seconds: int = 7200, force: bool = False
    ) -> bool: ...

    async def release_lock(self, name: str, owner: str) -> None: ...

    async def summary(self, run_id: str) -> dict: ...


def new_device_run(run_id: str, device: Device) -> dict:
    """The document for one device at the start of a run."""
    created_at = now()
    return {
        "run_id": run_id,
        "device": device.name,
        "platform": device.platform,
        "state": State.PENDING.value,
        "created_at": created_at,
        "updated_at": created_at,
        "history": [{"at": created_at, "from": None, "to": State.PENDING.value, "detail": ""}],
    }


def duration_percentiles(durations: list[int]) -> dict:
    """p50, p95 and max of the per-device durations, in milliseconds."""
    durations = sorted(durations)
    return {
        "p50": statistics.median(durations) if durations else None,
        "p95": durations[int(len(durations) * 0.95) - 1] if len(durations) >= 20 else None,
        "max": durations[-1] if durations else None,
    }


class MongoStore(RolloutStore):
    """Production RolloutStore implementation backed by MongoDB."""

    def __init__(self, url: str, db: str = "net_rollout") -> None:
        self.client: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(
            url, serverSelectionTimeoutMS=5000, tz_aware=True
        )
        self.db = self.client[db]

    async def ensure_indexes(self) -> None:
        await self.db.devices.create_index("name", unique=True)
        await self.db.device_runs.create_index(
            [("run_id", ASCENDING), ("device", ASCENDING)], unique=True
        )
        await self.db.device_runs.create_index([("run_id", ASCENDING), ("state", ASCENDING)])
        await self.db.events.create_index([("run_id", ASCENDING), ("ts", ASCENDING)])
        await self.db.events.create_index([("run_id", ASCENDING), ("device", ASCENDING)])

    async def close(self) -> None:
        await self.client.close()

    # ---- source of truth ----------------------------------------------------

    async def upsert_device(self, device: Device) -> None:
        await self.db.devices.update_one(
            {"name": device.name}, {"$set": device.__dict__}, upsert=True
        )

    async def upsert_policy(self, policy: Policy) -> None:
        await self.db.policies.update_one(
            {"_id": policy.id},
            {
                "$set": {
                    "prefix_list": policy.prefix_list,
                    "prefixes": list(policy.prefixes),
                    "description": policy.description,
                }
            },
            upsert=True,
        )

    async def devices(self, names: list[str] | None = None) -> list[Device]:
        query = {"name": {"$in": names}} if names is not None else {}
        device_documents = await self.db.devices.find(query, {"_id": 0}).sort("name", 1).to_list()
        return [Device(**device_document) for device_document in device_documents]

    async def policy(self, policy_id: str) -> Policy | None:
        policy_document = await self.db.policies.find_one({"_id": policy_id})
        if not policy_document:
            return None
        return Policy(
            id=policy_document["_id"],
            prefix_list=policy_document["prefix_list"],
            prefixes=tuple(policy_document["prefixes"]),
            description=policy_document.get("description", ""),
        )

    # ---- runs ---------------------------------------------------------------

    async def create_run(self, run_document: dict) -> None:
        await self.db.runs.insert_one(dict(run_document))

    async def update_run(self, run_id: str, **fields: Any) -> None:
        await self.db.runs.update_one({"_id": run_id}, {"$set": fields})

    async def run(self, run_id: str) -> dict | None:
        return await self.db.runs.find_one({"_id": run_id})

    async def create_device_runs(self, run_id: str, devices: list[Device]) -> None:
        if devices:
            await self.db.device_runs.insert_many(
                [new_device_run(run_id, device) for device in devices]
            )

    async def get_device_runs(self, run_id: str) -> list[dict]:
        cursor = self.db.device_runs.find({"run_id": run_id}, {"_id": 0}).sort("device", 1)
        return await cursor.to_list()

    async def device_run(self, run_id: str, device_name: str) -> dict | None:
        return await self.db.device_runs.find_one(
            {"run_id": run_id, "device": device_name}, {"_id": 0}
        )

    async def transition(
        self,
        run_id: str,
        device_name: str,
        old: State,
        new: State,
        detail: str = "",
        **fields: Any,
    ) -> bool:
        """Atomic: only moves if the device is still in the old state."""
        check_transition(old, new)
        moved_at = now()
        update_result = await self.db.device_runs.update_one(
            {"run_id": run_id, "device": device_name, "state": old.value},
            {
                "$set": {**fields, "state": new.value, "updated_at": moved_at},
                "$push": {
                    "history": {
                        "at": moved_at,
                        "from": old.value,
                        "to": new.value,
                        "detail": detail,
                    }
                },
            },
        )
        return update_result.modified_count == 1

    async def add_event(self, event_document: dict) -> None:
        await self.db.events.insert_one(dict(event_document))

    async def events(
        self, run_id: str, device_name: str | None = None, limit: int = 1000
    ) -> list[dict]:
        """Return the newest events, ordered from oldest to newest."""
        query = {"run_id": run_id, **({"device": device_name} if device_name else {})}
        cursor = self.db.events.find(query, {"_id": 0}).sort("ts", -1).limit(limit)
        return list(reversed(await cursor.to_list()))

    async def acquire_lock(
        self, name: str, owner: str, ttl_seconds: int = 7200, force: bool = False
    ) -> bool:
        """Take the lock. force=True takes it from another owner (one that has crashed)."""
        locked_at = now()
        if force:
            await self.db.locks.delete_many({"_id": name})
        else:
            await self.db.locks.delete_many({"_id": name, "expires_at": {"$lt": locked_at}})
        try:
            await self.db.locks.insert_one(
                {
                    "_id": name,
                    "owner": owner,
                    "at": locked_at,
                    "expires_at": locked_at + timedelta(seconds=ttl_seconds),
                }
            )
        except DuplicateKeyError:
            lock = await self.db.locks.find_one({"_id": name})
            return bool(lock and lock["owner"] == owner)
        return True

    async def release_lock(self, name: str, owner: str) -> None:
        await self.db.locks.delete_one({"_id": name, "owner": owner})

    async def summary(self, run_id: str) -> dict:
        """Computed in MongoDB, so it is cheap even for thousands of devices."""
        facets: dict[str, Any]
        [facets] = await (
            await self.db.device_runs.aggregate(
                [
                    {"$match": {"run_id": run_id}},
                    {
                        "$facet": {
                            "by_state": [{"$group": {"_id": "$state", "count": {"$sum": 1}}}],
                            "by_error": [
                                {"$match": {"error": {"$exists": True}}},
                                {"$group": {"_id": "$error.kind", "count": {"$sum": 1}}},
                            ],
                            "totals": [
                                {
                                    "$group": {
                                        "_id": None,
                                        "devices": {"$sum": 1},
                                        "retries": {"$sum": {"$ifNull": ["$retries", 0]}},
                                        "durations": {"$push": "$duration_ms"},
                                    }
                                }
                            ],
                        }
                    },
                ]
            )
        ).to_list()
        totals: dict[str, Any] = (
            facets["totals"][0]
            if facets["totals"]
            else {"devices": 0, "retries": 0, "durations": []}
        )
        return {
            "devices": totals["devices"],
            "by_state": dict(
                sorted((group["_id"], group["count"]) for group in facets["by_state"])
            ),
            "by_error": dict(
                sorted((group["_id"], group["count"]) for group in facets["by_error"])
            ),
            "retries": totals["retries"],
            "duration_ms": duration_percentiles(
                [duration for duration in totals["durations"] if duration is not None]
            ),
        }
