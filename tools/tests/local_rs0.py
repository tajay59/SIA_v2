"""Three throwaway MongoDB members on this computer, without Docker: a replica set `rs0` with logins, the roles the DB
kit gives Stores (data/access-stores.yml) and the schema step run by its own login. For test_load_rs0_mongo.py.

Needs a `mongod` program (MONGOD_BIN). Everything lives in the folder given; `stop()` ends only what was started here.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml
from pymongo import AsyncMongoClient, MongoClient
from pymongo.errors import PyMongoError

ACCESS = Path(__file__).parent / "data" / "access-stores.yml"
PORTS = (29171, 29172, 29173)
PASSWORD = "made-up-" + "x" * 8


class LocalRs0:
    def __init__(self, base: Path, mongod: str, ports: tuple[int, ...] = PORTS) -> None:
        self.base, self.mongod, self.ports = base, mongod, ports
        self.running: dict[int, subprocess.Popen[bytes]] = {}

    # ---------------------------------------------------------------- members
    def start_member(self, port: int) -> None:
        data = self.base / str(port)
        data.mkdir(parents=True, exist_ok=True)
        key = self.base / "key"
        if not key.exists():
            key.write_text("bWFkZXVwa2V5Zm9ydGVzdHM", encoding="ascii")
        args = [
            *(self.mongod, "--dbpath", str(data), "--port", str(port), "--bind_ip", "127.0.0.1", "--replSet", "rs0"),
            *("--keyFile", str(key), "--wiredTigerCacheSizeGB", "0.25", "--oplogSize", "64"),
            *("--logpath", str(self.base / f"{port}.log"), "--logappend"),
        ]
        self.running[port] = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def kill_member(self, port: int) -> None:
        p = self.running.pop(port)
        p.kill()
        p.wait(30)

    def stop(self) -> None:
        for port in list(self.running):
            with contextlib.suppress(Exception):
                self.kill_member(port)

    # ---------------------------------------------------------------- connections
    def url(self, user: str = "root", *, direct: int | None = None) -> str:
        hosts = f"127.0.0.1:{direct}" if direct else ",".join(f"127.0.0.1:{p}" for p in self.ports)
        how = "directConnection=true" if direct else "replicaSet=rs0&w=majority&retryWrites=true"
        return (
            f"mongodb://{user}:{PASSWORD}@{hosts}/?{how}&authSource=admin&serverSelectionTimeoutMS=15000&maxPoolSize=10"
        )

    def root(self) -> Any:
        return MongoClient(self.url())

    def primary(self) -> int:
        with self.root() as c:
            return int(str(c.admin.command("hello")["primary"]).split(":")[1])

    def wait_healthy(self, members: int = 3, seconds: float = 60) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            with contextlib.suppress(PyMongoError), self.root() as c:
                states = [m["stateStr"] for m in c.admin.command("replSetGetStatus")["members"]]
                if states.count("PRIMARY") == 1 and states.count("SECONDARY") == members - 1:
                    return
            time.sleep(0.5)
        raise RuntimeError("the replica set did not become healthy")

    # ---------------------------------------------------------------- set-up
    def start(self) -> None:
        for port in self.ports:
            self.start_member(port)
        # The first member through the localhost exception: initiate, then the administrator.
        first = f"mongodb://127.0.0.1:{self.ports[0]}/?directConnection=true&serverSelectionTimeoutMS=30000"
        with MongoClient(first) as c:
            members = [{"_id": i, "host": f"127.0.0.1:{p}"} for i, p in enumerate(self.ports)]
            members[0]["priority"] = 2
            c.admin.command(
                "replSetInitiate", {"_id": "rs0", "members": members, "settings": {"electionTimeoutMillis": 2000}}
            )
            for _ in range(120):
                if c.admin.command("hello").get("isWritablePrimary"):
                    break
                time.sleep(0.25)
            c.admin.command("createUser", "root", pwd=PASSWORD, roles=["root"])
        self.wait_healthy()
        access = yaml.safe_load(ACCESS.read_text(encoding="utf-8"))
        with self.root() as c:
            for name, role in access["roles"].items():
                privileges = []
                for ns, actions in role["privileges"].items():
                    db, coll = ns.split(".", 1)
                    privileges.append(
                        {"resource": {"db": db, "collection": "" if coll == "*" else coll}, "actions": actions}
                    )
                c.admin.command("createRole", name, privileges=privileges, roles=[])
            for name, user in access["users"].items():
                c.admin.command("createUser", name, pwd=PASSWORD, roles=[user["role"]])

    def schema_step(self, service: str = "all", *, check_only: bool = False) -> list[str]:
        """The real step (cimh_common.schema_step), with the login the DB kit gives it."""
        from cimh_common import schema_step

        lines: list[str] = []

        async def run() -> None:
            client: Any = AsyncMongoClient(self.url("stores-schema"), tz_aware=True)
            try:
                await schema_step.run(client.inventory, service, check_only=check_only, out=lines.append)
            finally:
                await client.close()

        asyncio.run(run())
        return lines

    def login_files(self, folder: Path) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        for s in ("identity", "catalog", "inventory", "order", "document", "media"):
            (folder / f"mongo_url_{s}").write_text(self.url(f"stores-{s}") + "\n", encoding="utf-8")
        return folder

    def empty(self) -> None:
        """Documents out, schema kept (as root: no Stores login may do this)."""
        with self.root() as c:
            for name in c.inventory.list_collection_names():
                if name not in ("xuser", "stores_schema") and not name.startswith("system."):
                    c.inventory[name].delete_many({})


if __name__ == "__main__":  # python local_rs0.py <folder>: leaves it running until Enter, for trying things by hand
    rs = LocalRs0(Path(sys.argv[1]), os.environ["MONGOD_BIN"])
    try:
        rs.start()
        print(json.dumps(rs.schema_step(), indent=1), rs.url())
        input("Enter stops it ")
    finally:
        rs.stop()
