"""The graphics cards Sunshine can encode with, as the kernel lists them.

Read from files: ``nvidia-smi`` or ``lspci`` wake a sleeping card of a hybrid
notebook and hold the window back while they answer.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

DRM_ROOT = Path("/sys/class/drm")
# One folder per card the NVIDIA driver runs. NVENC belongs to that driver;
# with nouveau the card has a render node and no NVENC.
NVIDIA_CARDS = Path("/proc/driver/nvidia/gpus")
_INTEL = "0x8086"


@dataclass(frozen=True)
class RenderNode:
    device: str  # /dev/dri/renderD128
    intel: bool


def render_nodes(root: Path = DRM_ROOT) -> list[RenderNode]:
    nodes = []
    for path in sorted(root.glob("renderD*")):
        try:
            vendor = (path / "device" / "vendor").read_text(encoding="ascii").strip()
        except OSError:
            vendor = ""  # not a PCI card (most ARM boards)
        nodes.append(RenderNode(f"/dev/dri/{path.name}", vendor == _INTEL))
    return nodes


def has_nvenc(cards: Path = NVIDIA_CARDS) -> bool:
    try:
        return any(cards.iterdir())
    except OSError:
        return False
