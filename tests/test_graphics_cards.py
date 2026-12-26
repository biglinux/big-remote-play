"""Which encoders the graphics card list offers, from the kernel's own lists."""

from __future__ import annotations

import pytest

pytest.importorskip("gi")

from big_remote_play.host import graphics_cards
from big_remote_play.ui.host_view import HostView


@pytest.fixture
def computer(tmp_path, monkeypatch):
    """A computer whose render nodes and NVIDIA driver the test chooses."""
    nodes, nvidia = graphics_cards.render_nodes, graphics_cards.has_nvenc
    monkeypatch.setattr(graphics_cards, "render_nodes", lambda: nodes(tmp_path / "drm"))
    monkeypatch.setattr(graphics_cards, "has_nvenc", lambda: nvidia(tmp_path / "nvidia"))

    def build(*vendors: str, nvidia_driver: bool = False) -> list[tuple[str, str]]:
        for number, vendor in enumerate(vendors, 128):
            device = tmp_path / "drm" / f"renderD{number}" / "device"
            device.mkdir(parents=True)
            if vendor:
                (device / "vendor").write_text(vendor + "\n")
        if nvidia_driver:
            (tmp_path / "nvidia" / "0000:01:00.0").mkdir(parents=True)
        cards = HostView.detect_gpus(None)  # type: ignore[arg-type]
        return [(card["encoder"], card["adapter"]) for card in cards]

    return build


ALWAYS = [("vulkan", "auto"), ("software", "auto"), ("auto", "auto")]


def test_quick_sync_uses_the_node_of_the_intel_card(computer):
    assert computer("0x10de", "0x8086", nvidia_driver=True) == [
        ("nvenc", "auto"),
        ("vaapi", "/dev/dri/renderD128"),
        ("vaapi", "/dev/dri/renderD129"),
        *ALWAYS,
    ]
    assert [card["adapter"] for card in HostView.detect_gpus(None) if "Quick Sync" in card["label"]] == ["/dev/dri/renderD129"]  # type: ignore[arg-type]


def test_two_intel_cards_have_two_names(computer):
    computer("0x8086", "0x8086")
    names = [card["label"] for card in HostView.detect_gpus(None) if card["encoder"] == "vaapi"]  # type: ignore[arg-type]
    assert "Quick Sync" in names[0] and "renderD129" in names[1]


def test_an_intel_chipset_is_not_intel_graphics(computer):
    """Only a render node counts: an AMD card beside an Intel chipset has no Quick Sync."""
    assert computer("0x1002") == [("vaapi", "/dev/dri/renderD128"), *ALWAYS]
    assert not any("Quick Sync" in card["label"] for card in HostView.detect_gpus(None))  # type: ignore[arg-type]


def test_nvidia_without_its_driver_has_no_nvenc(computer):
    assert computer("0x10de") == [("vaapi", "/dev/dri/renderD128"), *ALWAYS]


def test_a_card_that_is_not_pci_is_still_offered(computer):
    assert computer("") == [("vaapi", "/dev/dri/renderD128"), *ALWAYS]


def test_a_computer_without_graphics_card(computer):
    assert computer() == ALWAYS
