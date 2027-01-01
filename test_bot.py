import asyncio
import datetime as dt

import bot

D = dt.date


def test_parse_due():
    today = D(2026, 12, 23)
    assert bot.parse_due("14.1.", today) == D(2027, 1, 14)  # už letos proběhlo → příští rok
    assert bot.parse_due("31.12", today) == D(2026, 12, 31)
    assert bot.parse_due(" 1. 1. 2028 ", today) == D(2028, 1, 1)
    for bad in ("zítra", "32.1.", "14/1"):
        try:
            bot.parse_due(bad, today)
            assert False, bad
        except ValueError:
            pass


def test_due_note():
    assert [bot.due_note(d) for d in (8, 7, 5, 3, 2, 1, 0)] == [None, "za 7 dní", None, "za 3 dny", None, "zítra", "dnes"]
    assert bot.due_note(-2) == "po termínu (2 d)"


def test_github_name():
    assert bot.GH_NAME.fullmatch("max-novak") and not bot.GH_NAME.fullmatch("max@mail.cz")
    assert not bot.GH_NAME.fullmatch("a/../b") and not bot.GH_NAME.fullmatch("-x")


def test_unaccent():
    assert bot.unaccent("Důležité").startswith(bot.unaccent("dulezite"))


def test_board_and_ui():
    async def run():
        tasks = [{"what": "Tabulky", "who": "Alex", "due": "2027-01-01"}, {"what": "Manuál", "who": "Dan", "due": "2027-01-01"},
                 {"what": "Vizitky", "who": "všichni", "due": "2027-01-14"}, {"what": "Web", "who": "Max", "due": "2027-01-16"}]
        emb = bot.board_embed({"tasks": tasks}, D(2027, 1, 5))
        lines = emb.description.split("\n")
        assert len(lines) == 4 and "Alex" in lines[0] and "po termínu" in lines[0]
        assert "Max" in lines[3] and "po termínu" not in lines[3]
        assert len(bot.Board().children) == 4 and bot.Board().is_persistent()
        bot.AddTask().to_dict(), bot.Upload().to_dict()  # Discord payload se sestaví
    asyncio.run(run())


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("ok")
