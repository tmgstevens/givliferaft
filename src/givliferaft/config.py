from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Config:
    givenergy_api_key: str
    givenergy_inverter_serial: str

    octopus_api_key: str
    octopus_account_number: str
    octopus_import_mpan: str
    octopus_export_mpan: str
    octopus_meter_serial: str

    vm_url: str

    @classmethod
    def from_env(cls) -> Config:
        def require(key: str) -> str:
            val = os.environ.get(key)
            if not val:
                raise RuntimeError(f"Missing required environment variable: {key}")
            return val

        return cls(
            givenergy_api_key=require("GIVENERGY_API_KEY"),
            givenergy_inverter_serial=require("GIVENERGY_INVERTER_SERIAL"),
            octopus_api_key=require("OCTOPUS_API_KEY"),
            octopus_account_number=require("OCTOPUS_ACCOUNT_NUMBER"),
            octopus_import_mpan=require("OCTOPUS_IMPORT_MPAN"),
            octopus_export_mpan=require("OCTOPUS_EXPORT_MPAN"),
            octopus_meter_serial=require("OCTOPUS_METER_SERIAL"),
            vm_url=os.environ.get("VM_URL", "http://localhost:8428"),
        )
