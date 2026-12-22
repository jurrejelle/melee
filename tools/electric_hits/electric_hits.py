#!/usr/bin/env python3
"""Follow Dolphin's log file and send a shock when the target player is hit by
an electric move.

The game side is the `[ELECTRIC_HIT]` OSReport in src/melee/ft/ftcoll.c.
See electric_hits.example.toml for the configuration.
"""

import json
import re
import threading
import time
import tomllib
import urllib.request
from argparse import ArgumentParser
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, NamedTuple

DEFAULT_CONFIG = Path(__file__).with_name("electric_hits.toml")
DEFAULT_LOG = Path.home() / ".local/share/dolphin-emu/Logs/dolphin.log"
HIT_RE = re.compile(rb"\[ELECTRIC_HIT\] player=(\d+) knockback=(-?\d+(?:\.\d+)?)")

APP_NAME = "melee-electric-hits"
PISHOCK_URL = "https://do.pishock.com/api/apioperate"
OPENSHOCK_URL = "https://api.openshock.app"
PISHOCK_SUCCESS = {"Operation Succeeded.", "Operation Attempted."}
MAX_DURATION = 15
REQUEST_TIMEOUT = 5


class ElectricHit(NamedTuple):
    player: int
    knockback: float


class ConfigError(Exception):
    pass


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@dataclass
class Config:
    provider: str
    target_player: int
    min_strength: int
    max_strength: int
    duration: float
    credentials: dict[str, str]
    max_knockback: float = 150.0
    log: Path = DEFAULT_LOG

    @classmethod
    def load(cls, path: Path) -> "Config":
        try:
            with path.open("rb") as f:
                data = tomllib.load(f)
        except FileNotFoundError:
            raise ConfigError(
                f"{path} not found, copy electric_hits.example.toml to it"
            ) from None
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"{path}: {e}") from None

        try:
            provider = data["provider"]
            if provider not in ("pishock", "openshock"):
                raise ConfigError('provider must be "pishock" or "openshock"')
            config = cls(
                provider=provider,
                target_player=data["target_player"],
                min_strength=data["min_strength"],
                max_strength=data["max_strength"],
                duration=data["duration"],
                credentials=data[provider],
                max_knockback=data.get("max_knockback", cls.max_knockback),
                log=Path(data.get("log", cls.log)).expanduser(),
            )
        except KeyError as e:
            raise ConfigError(f"missing setting {e}") from None
        config.validate()
        return config

    def validate(self) -> None:
        if type(self.target_player) is not int or not 1 <= self.target_player <= 6:
            raise ConfigError("target_player must be a whole number from 1 to 6")
        if type(self.min_strength) is not int or type(self.max_strength) is not int:
            raise ConfigError("min_strength and max_strength must be whole numbers")
        if not 1 <= self.min_strength <= self.max_strength <= 100:
            raise ConfigError("need 1 <= min_strength <= max_strength <= 100")
        if not is_number(self.max_knockback) or not self.max_knockback > 0:
            raise ConfigError("max_knockback must be a number above 0")

        shortest = 0.1 if self.provider == "pishock" else 0.3
        if (
            not is_number(self.duration)
            or not shortest <= self.duration <= MAX_DURATION
        ):
            raise ConfigError(
                f"{self.provider} duration must be {shortest} to {MAX_DURATION} seconds"
            )
        if (
            self.provider == "pishock"
            and self.duration > 1.5
            and self.duration != int(self.duration)
        ):
            raise ConfigError("pishock durations above 1.5 must be whole seconds")

        required = {
            "pishock": ("username", "api_key", "share_code"),
            "openshock": ("api_token", "shocker_id"),
        }[self.provider]
        for key in required:
            if not self.credentials.get(key):
                raise ConfigError(f"[{self.provider}] {key} is not set")

    def strength(self, knockback: float) -> int:
        scale = min(max(knockback / self.max_knockback, 0.0), 1.0)
        return round(
            self.min_strength + scale * (self.max_strength - self.min_strength)
        )


def post_json(url: str, body: dict[str, Any], headers: dict[str, str]) -> str:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "User-Agent": f"{APP_NAME}/1.0",
            **headers,
        },
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        return response.read().decode()


def shock_pishock(config: Config, strength: int) -> None:
    duration = config.duration
    # PiShock takes whole seconds, or 100-1500 for milliseconds
    api_duration = (
        int(duration) if duration == int(duration) else round(duration * 10) * 100
    )
    result = post_json(
        PISHOCK_URL,
        {
            "Username": config.credentials["username"],
            "Apikey": config.credentials["api_key"],
            "Code": config.credentials["share_code"],
            "Name": APP_NAME,
            "Op": 0,  # shock
            "Intensity": strength,
            "Duration": api_duration,
        },
        {},
    )
    # Errors are also reported with HTTP 200
    if result.strip().strip('"') not in PISHOCK_SUCCESS:
        raise RuntimeError(f"PiShock: {result}")


def shock_openshock(config: Config, strength: int) -> None:
    base_url = config.credentials.get("api_url", OPENSHOCK_URL).rstrip("/")
    post_json(
        f"{base_url}/2/shockers/control",
        {
            "shocks": [
                {
                    "id": config.credentials["shocker_id"],
                    "type": "Shock",
                    "intensity": strength,
                    "duration": round(config.duration * 1000),
                    "exclusive": True,
                }
            ],
            "customName": APP_NAME,
        },
        {"OpenShockToken": config.credentials["api_token"]},
    )


class Shocker:
    """Sends shocks in the background, one at a time.

    Hits that land during a shock are dropped rather than queued, so multi-hit
    moves can't build up a backlog that keeps firing after the fact.
    """

    def __init__(self, config: Config, dry_run: bool = False) -> None:
        self.config = config
        self.dry_run = dry_run
        self.busy = threading.Lock()

    def shock(self, strength: int) -> bool:
        """Start a shock, or return False if one is still in progress."""
        if not self.busy.acquire(blocking=False):
            return False
        threading.Thread(target=self._run, args=(strength,), daemon=True).start()
        return True

    def _run(self, strength: int) -> None:
        send = {"pishock": shock_pishock, "openshock": shock_openshock}
        try:
            if not self.dry_run:
                send[self.config.provider](self.config, strength)
        except Exception as e:  # keep listening whatever the API does
            print(f"Shock failed: {e}", flush=True)
        finally:
            # Also after errors: a timed out request may still have fired
            time.sleep(self.config.duration)
            self.busy.release()


def follow(path: Path, interval: float = 0.01) -> Iterator[bytes]:
    """Yield complete lines appended to `path` from now on."""
    pos = path.stat().st_size if path.exists() else 0
    pending = b""
    while True:
        size = path.stat().st_size if path.exists() else 0
        if size < pos:  # log was truncated or recreated
            pos = 0
            pending = b""
        if size == pos:
            time.sleep(interval)
            continue
        with path.open("rb") as f:
            f.seek(pos)
            data = f.read()
        pos += len(data)
        *lines, pending = (pending + data).split(b"\n")
        yield from lines


def electric_hits(path: Path) -> Iterator[ElectricHit]:
    for line in follow(path):
        if match := HIT_RE.search(line):
            yield ElectricHit(int(match[1]), float(match[2]))


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument(
        "config", nargs="?", type=Path, default=DEFAULT_CONFIG, help="TOML config file"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print shocks without sending them"
    )
    args = parser.parse_args()

    try:
        config = Config.load(args.config)
    except ConfigError as e:
        parser.error(str(e))

    shocker = Shocker(config, args.dry_run)
    print(
        f"Watching {config.log} for hits on P{config.target_player}"
        f" ({'dry run' if args.dry_run else config.provider})",
        flush=True,
    )
    try:
        for hit in electric_hits(config.log):
            if hit.player != config.target_player:
                continue
            strength = config.strength(hit.knockback)
            sent = shocker.shock(strength)
            print(
                f"P{hit.player} hit, knockback {hit.knockback}: "
                + (
                    f"shock {strength}% for {config.duration}s"
                    if sent
                    else "skipped, shock in progress"
                ),
                flush=True,
            )
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
