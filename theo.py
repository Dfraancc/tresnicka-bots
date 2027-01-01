"""Theo Li: nástěnka zásilek. Produkt + tracking číslo, stav se sám obnovuje (Packeta)."""
import asyncio
import html
import json
import os
import re
import unicodedata
from pathlib import Path

import aiohttp
import discord
from discord import ui
from discord.ext import tasks

HERE = Path(__file__).parent
DATA = HERE / "theo.json"

if (HERE / ".env").exists():
    for line in (HERE / ".env").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

CHANNEL = os.environ.get("THEO_CHANNEL", "zasilky")

SEED = []  # zásilky pro úplně první start: {"name": ..., "url": ..., "no": ...}


# ---------- čistá logika (testuje test_theo.py) ----------

def unaccent(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s.lower()) if not unicodedata.combining(c))


def is_packeta(no: str) -> bool:
    return re.fullmatch(r"Z\d{8,12}", no) is not None


def track_url(no: str) -> str:
    # shortcut: stav umíme číst jen u Packety, ostatní dopravci dostanou jen odkaz na 17TRACK;
    # až budou potřeba, přidat API trackovací služby
    return f"https://tracking.packeta.com/cs/{no}" if is_packeta(no) else f"https://t.17track.net/en#nums={no}"


def parse_packeta(page: str) -> dict:
    """Z veřejné stránky sledování vytáhne stav, místo doručení a poslední událost."""
    text = re.sub(r"<script.*?</script>|<style.*?</style>", "", page, flags=re.S)
    lines = [l.strip() for l in html.unescape(re.sub(r"<[^>]+>", "\n", text)).split("\n") if l.strip()]
    status = place = last = None
    for i, l in enumerate(lines):
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if l.startswith("Sledování zásilky:") and re.match(r"\d+\.\s", nxt):
            status = re.sub(r"^\d+\.\s*", "", nxt)
        elif l == "ZPŮSOB DORUČENÍ":
            place = nxt
        elif last is None and re.fullmatch(r"\d{1,2}\. \d{1,2}\. \d{4}", l) and i > 0:
            when = f"{l} {nxt}" if re.fullmatch(r"\d{1,2}:\d{2}", nxt) else l
            last = f"{lines[i - 1]} ({when})"
    if not status:
        raise ValueError("Na stránce Packety není stav zásilky.")
    return {"status": status, "place": place, "last": last}


def load() -> dict:
    if DATA.exists():
        return json.loads(DATA.read_text())
    return {"items": [dict(s) for s in SEED], "board_msg": None}


def save(state: dict) -> None:
    tmp = DATA.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    tmp.replace(DATA)  # atomicky, ať pád uprostřed zápisu nesmaže zásilky


def board_embeds(state: dict) -> list:
    embeds = []
    for it in state["items"][:10]:  # Discord dovolí nejvýš 10 embedů ve zprávě
        lines = [f"**{it.get('status') or 'Stav neznámý'}**"]
        if it.get("last"):
            lines.append(it["last"])
        if it.get("place"):
            lines.append(f"Kam: {it['place']}")
        lines.append(f"[{it['no']}]({track_url(it['no'])}) · {'Packeta' if is_packeta(it['no']) else 'sledování odkazem'}")
        e = discord.Embed(title=it["name"][:250], url=it["url"], description="\n".join(lines), color=0x111111)
        if it.get("image"):
            e.set_thumbnail(url=it["image"])
        embeds.append(e)
    return embeds


# ---------- bot ----------

state = load()
bot = discord.Client(intents=discord.Intents.default())
board_lock = asyncio.Lock()
http: aiohttp.ClientSession = None  # type: ignore


def board_channel():
    for guild in bot.guilds:
        for ch in guild.text_channels:
            if unaccent(ch.name).startswith(unaccent(CHANNEL)):
                return ch
    return None


async def refresh(it: dict) -> bool:
    """Načte stav zásilky. Vrací True, když se změnil."""
    if not is_packeta(it["no"]):
        return False
    try:
        async with http.get(track_url(it["no"]), timeout=aiohttp.ClientTimeout(total=30)) as r:
            new = parse_packeta(await r.text())
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
        print(f"Packeta {it['no']}: {e}")
        return False
    # první načtení není změna, jinak by bot po startu hlásil každou zásilku
    changed = it.get("status") is not None and (it["status"], it.get("last")) != (new["status"], new["last"])
    it.update(new)
    return changed


async def repost_board():
    """Smaže starou nástěnku a pošle novou, takže je vždy poslední zprávou v kanálu."""
    ch = board_channel()
    if ch is None:
        return
    async with board_lock:
        if state.get("board_msg"):
            try:
                await ch.get_partial_message(state["board_msg"]).delete()
            except discord.HTTPException:
                pass
        extra = len(state["items"]) - 10
        content = f"Zásilky ({len(state['items'])})" + (f", dalších {extra} se nevešlo" if extra > 0 else "")
        msg = await ch.send(content if state["items"] else "Žádné zásilky.", embeds=board_embeds(state), view=Board())
        state["board_msg"] = msg.id
        save(state)


class AddItem(ui.Modal, title="Nová zásilka"):
    name = ui.Label(text="Název produktu", component=ui.TextInput(max_length=100))
    url = ui.Label(text="Odkaz na produkt", component=ui.TextInput(max_length=500, placeholder="https://"))
    no = ui.Label(text="Tracking číslo", component=ui.TextInput(max_length=40))
    image = ui.Label(text="Obrázek (odkaz, nepovinné)",
                     component=ui.TextInput(max_length=500, required=False, placeholder="https://"))

    async def on_submit(self, interaction: discord.Interaction):
        url, image = self.url.component.value.strip(), self.image.component.value.strip()
        no = re.sub(r"\s+", "", self.no.component.value).upper()
        if not url.startswith("https://") or (image and not image.startswith("https://")):
            return await interaction.response.send_message("Odkazy musí začínat https://", ephemeral=True)
        if not re.fullmatch(r"[A-Z0-9]{6,40}", no):
            return await interaction.response.send_message("Tracking číslo: jen písmena a číslice.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        it = {"name": self.name.component.value, "url": url, "no": no, "image": image or None}
        await refresh(it)
        state["items"].append(it)
        save(state)
        await interaction.followup.send("Přidáno.", ephemeral=True)
        await repost_board()


class RemoveSelect(ui.Select):
    def __init__(self):
        # Discord dovolí nejvýš 25 voleb
        super().__init__(placeholder="Kterou zásilku odebrat?", options=[
            discord.SelectOption(label=f"{it['name']} ({it['no']})"[:100], value=str(i))
            for i, it in enumerate(state["items"][:25])])

    async def callback(self, interaction: discord.Interaction):
        i = int(self.values[0])
        if i < len(state["items"]):
            gone = state["items"].pop(i)
            save(state)
            await interaction.response.edit_message(content=f"Odebráno: {gone['name']}", view=None)
            await repost_board()


class Board(ui.View):
    def __init__(self):
        super().__init__(timeout=None)  # persistentní: tlačítka fungují i po restartu

    @ui.button(label="Přidat zásilku", style=discord.ButtonStyle.primary, custom_id="theo:add")
    async def add(self, interaction: discord.Interaction, _):
        await interaction.response.send_modal(AddItem())

    @ui.button(label="Odebrat", style=discord.ButtonStyle.secondary, custom_id="theo:remove")
    async def remove(self, interaction: discord.Interaction, _):
        if not state["items"]:
            return await interaction.response.send_message("Žádné zásilky.", ephemeral=True)
        view = ui.View(timeout=120)
        view.add_item(RemoveSelect())
        await interaction.response.send_message(view=view, ephemeral=True)


@tasks.loop(minutes=30)
async def poll():
    ch = board_channel()
    if ch is None:
        return
    news = [f"**{it['name']}**: {it['status']}" + (f"\n{it['last']}" if it.get("last") else "")
            for it in state["items"] if await refresh(it)]
    if news:
        save(state)
        await ch.send("Změna u zásilky:\n" + "\n".join(news))
        await repost_board()


@poll.before_loop
async def before_poll():
    await bot.wait_until_ready()


@bot.event
async def setup_hook():
    global http
    http = aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) theo-li-bot"})
    bot.add_view(Board())
    poll.start()


@bot.event
async def on_ready():
    if getattr(bot, "started", False):  # on_ready chodí i po reconnectu
        return
    bot.started = True
    if board_channel() is None:
        print(f"Nenašel jsem kanál začínající na '{CHANNEL}'.")
    for it in state["items"]:
        await refresh(it)
    await repost_board()


@bot.event
async def on_message(message: discord.Message):
    if message.author != bot.user and message.channel == board_channel():
        await repost_board()


if __name__ == "__main__":
    bot.run(os.environ["THEO_TOKEN"])
