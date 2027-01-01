import asyncio
from pathlib import Path

import theo

FIXTURE = (Path(__file__).parent / "packeta_fixture.html").read_text(errors="ignore")


def test_parse_packeta():
    p = theo.parse_packeta(FIXTURE)
    assert p["status"] == "Čekáme na předání zásilky"
    assert p["place"].startswith("Z-BOX Praha 5")
    assert p["last"] == "O vaší zásilce už víme a čekáme, až nám ji odesílatel předá. (22. 12. 2026 05:12)"
    try:
        theo.parse_packeta("<html><body>Zásilka nenalezena</body></html>")
        assert False
    except ValueError:
        pass


def test_carrier():
    assert theo.is_packeta("Z1234567890") and not theo.is_packeta("LP00123456789CN")
    assert theo.track_url("Z1234567890") == "https://tracking.packeta.com/cs/Z1234567890"
    assert "17track" in theo.track_url("LP00123456789CN")


def test_board_and_ui():
    async def run():
        item = dict(name="Spona", url="https://example.com/p", no="Z1234567890", image="https://example.com/a.jpg", **theo.parse_packeta(FIXTURE))
        e = theo.board_embeds({"items": [item] * 12})
        assert len(e) == 10 and "Čekáme na předání" in e[0].description and e[0].thumbnail.url
        assert len(theo.Board().children) == 2 and theo.Board().is_persistent()
        theo.AddItem().to_dict()  # Discord payload se sestaví
    asyncio.run(run())


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ok")
