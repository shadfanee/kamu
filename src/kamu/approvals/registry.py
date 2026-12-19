"""The device registry: paired devices and their public keys.

A root-owned JSON file the gateway can read but not write. Format::

    {
      "version": 1,
      "devices": [
        {
          "device_id": "phone-1",
          "name": "Phone",
          "device_key": "<base64 X9.63 P-256 public key>",
          "approval_key": "<base64 X9.63 P-256 public key>",
          "revoked": false
        }
      ]
    }

Only ``approval_key`` can approve actions or sign control requests. The
``device_key`` identifies the device to the companion app's API and is never
accepted for approvals.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from kamu.approvals.signing import SignatureFormatError, load_public_key


class Device(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    device_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
    name: str = ""
    device_key: str
    approval_key: str
    revoked: bool = False

    @field_validator("device_key", "approval_key")
    @classmethod
    def _key(cls, v: str) -> str:
        try:
            load_public_key(v)
        except SignatureFormatError as e:
            raise ValueError(str(e)) from e
        return v


class RegistryFile(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    version: int = 1
    devices: tuple[Device, ...] = ()


class RegistryError(Exception):
    pass


@dataclass
class DeviceRegistry:
    """Reads the registry file, reloading when it changes on disk."""

    path: Path
    _mtime: tuple[int, int, int] | None = None
    _devices: dict[str, Device] | None = None

    def _load(self) -> dict[str, Device]:
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            self._mtime, self._devices = None, {}
            return {}
        key = (st.st_mtime_ns, st.st_size, st.st_ino)
        if self._devices is not None and key == self._mtime:
            return self._devices
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            reg = RegistryFile.model_validate(data)
        except (OSError, ValueError, ValidationError) as e:
            # Fail closed: an unreadable registry means no devices.
            self._mtime, self._devices = None, {}
            raise RegistryError(f"device registry {self.path} is invalid: {type(e).__name__}") from None
        if reg.version != 1:
            raise RegistryError("unsupported device registry version")
        devices: dict[str, Device] = {}
        for d in reg.devices:
            if d.device_id in devices:
                raise RegistryError(f"duplicate device_id {d.device_id!r}")
            if d.device_key == d.approval_key:
                raise RegistryError(f"device {d.device_id!r}: device_key and approval_key must differ")
            devices[d.device_id] = d
        self._mtime, self._devices = key, devices
        return devices

    def get(self, device_id: str) -> Device | None:
        try:
            return self._load().get(device_id)
        except RegistryError:
            return None

    def devices(self) -> list[Device]:
        return list(self._load().values())
