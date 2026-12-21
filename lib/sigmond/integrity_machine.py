"""The per-machine integrity row: which role this machine plays, each minute.

Stdlib only, like the sampler that calls it.
"""
import socket

from . import integrity

STAGES_BY_ROLE = {
    "receiver": ("usb", "fft", "sending"),
    "client": ("wire", "receive_queue", "client"),
    "both": ("usb", "fft", "sending", "wire", "receive_queue", "client"),
    "none": (),
}


def role(radiods: list, clients: list) -> str:
    """receiver = any radiod configured; client = any client line active."""
    receiver = bool(radiods)
    client = any(isinstance(c, dict) and c.get("active") for c in clients)
    if receiver and client:
        return "both"
    if receiver:
        return "receiver"
    if client:
        return "client"
    return "none"


def machine_name(station: str = None) -> str:
    """The station name when coordination names one, else the short hostname."""
    if station:
        return str(station)
    return socket.gethostname().split(".")[0].upper()


def machine_row(now: float, role: str, radiods: list, clients: list,
                stages: dict, not_counted: list, name: str = None) -> dict:
    return {"kind": "machine", "utc": integrity._utc_text(now),
            "machine": machine_name(name), "role": role,
            "radiods": [r[0] for r in radiods],
            "clients": [c.get("client") for c in clients if isinstance(c, dict)],
            "stages": stages, "not_counted": not_counted}
