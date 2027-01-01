"""Leon Green: nástěnka tasků, soubory na Nextcloudu, připomínky deadlinů, hudba."""
import asyncio
import datetime as dt
import json
import os
import random
import re
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote, unquote
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands, ui
from discord.ext import tasks

HERE = Path(__file__).parent
DATA = HERE / "data.json"
TZ = ZoneInfo("Europe/Prague")

if (HERE / ".env").exists():
    for line in (HERE / ".env").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

BOARD_CHANNEL = os.environ.get("BOARD_CHANNEL", "dulezity")
NC_URL = os.environ.get("NC_URL", "").rstrip("/")
NC_USER = os.environ.get("NC_USER", "")
NC_PASS = os.environ.get("NC_PASS", "")
NC_DIR = os.environ.get("NC_DIR", "Tresnicka").strip("/")
DAV = f"{NC_URL}/remote.php/dav/files/{quote(NC_USER)}/{quote(NC_DIR)}"

SEED = []  # úkoly pro úplně první start, např. {"what": "Hotový web", "who": "Max", "due": "2027-01-16"}


# ---------- čistá logika (testuje test_bot.py) ----------

def unaccent(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s.lower()) if not unicodedata.combining(c))


def parse_due(text: str, today: dt.date) -> dt.date:
    """'14.1.' nebo '14.1.2027'. Bez roku bere nejbližší budoucí výskyt."""
    m = re.fullmatch(r"\s*(\d{1,2})\.\s*(\d{1,2})\.?\s*(\d{4})?\s*", text)
    if not m:
        raise ValueError("Datum napiš jako 14.1. nebo 14.1.2027")
    day, month, year = int(m[1]), int(m[2]), m[3]
    if year:
        return dt.date(int(year), month, day)
    due = dt.date(today.year, month, day)
    return due if due >= today else dt.date(today.year + 1, month, day)


def due_note(days: int):
    """Text připomínky pro počet dní do deadlinu, nebo None, když se ten den nepřipomíná."""
    if days < 0:
        return f"po termínu ({-days} d)"
    return {0: "dnes", 1: "zítra", 3: "za 3 dny", 7: "za 7 dní"}.get(days)


def load() -> dict:
    if DATA.exists():
        return json.loads(DATA.read_text())
    return {"tasks": [dict(t) for t in SEED], "board_msg": None}


def save(state: dict) -> None:
    tmp = DATA.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1))
    tmp.replace(DATA)  # atomicky, ať pád uprostřed zápisu nesmaže tasky


def board_embed(state: dict, today: dt.date) -> discord.Embed:
    lines = []
    for t in sorted(state["tasks"], key=lambda t: t["due"]):
        due = dt.date.fromisoformat(t["due"])
        ts = int(dt.datetime.combine(due, dt.time(23, 59), TZ).timestamp())
        late = " · **po termínu**" if due < today else ""
        lines.append(f"**{due.day}.{due.month}.** · {t['who']} · {t['what']} (<t:{ts}:R>){late}")
    return discord.Embed(title="Tasky", description="\n".join(lines) or "Žádné tasky.", color=0x111111)


# ---------- bot ----------

state = load()
intents = discord.Intents.default()  # bez privilegovaných intentů
bot = discord.Client(intents=intents)
tree = app_commands.CommandTree(bot)
board_lock = asyncio.Lock()
http: aiohttp.ClientSession = None  # type: ignore


def board_channel():
    # /tasks umí nástěnku přestěhovat, jinak platí kanál z BOARD_CHANNEL
    if state.get("board_ch") and (ch := bot.get_channel(state["board_ch"])):
        return ch
    for guild in bot.guilds:
        for ch in guild.text_channels:
            if unaccent(ch.name).startswith(unaccent(BOARD_CHANNEL)):
                return ch
    return None


async def drop_board():
    ch = board_channel()
    if ch and state.get("board_msg"):
        try:
            await ch.get_partial_message(state["board_msg"]).delete()
        except discord.HTTPException:
            pass
    state["board_msg"] = None


async def repost_board():
    """Smaže starou nástěnku a pošle novou, takže je vždy poslední zprávou v kanálu."""
    ch = board_channel()
    if ch is None or state.get("hidden"):
        return
    async with board_lock:
        await drop_board()
        msg = await ch.send(embed=board_embed(state, dt.datetime.now(TZ).date()), view=Board())
        state["board_msg"] = msg.id
        save(state)


class AddTask(ui.Modal, title="Nový task"):
    what = ui.Label(text="Co", component=ui.TextInput(max_length=200))
    who = ui.Label(text="Kdo", component=ui.TextInput(max_length=60, placeholder="Max"))
    due = ui.Label(text="Deadline", component=ui.TextInput(max_length=12, placeholder="14.1."))

    async def on_submit(self, interaction: discord.Interaction):
        try:
            due = parse_due(self.due.component.value, dt.datetime.now(TZ).date())
        except ValueError as e:
            return await interaction.response.send_message(str(e) or "Neplatné datum.", ephemeral=True)
        state["tasks"].append({"what": self.what.component.value, "who": self.who.component.value,
                               "due": due.isoformat()})
        save(state)
        await interaction.response.send_message("Přidáno.", ephemeral=True)
        await repost_board()


class Upload(ui.Modal, title="Nahrát soubory"):
    files = ui.Label(text="Soubory", component=ui.FileUpload(max_values=10))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        out = []
        for a in self.files.component.values:
            name = os.path.basename(a.filename) or "soubor"
            async with http.put(f"{DAV}/{quote(name)}", data=await a.read()) as r:
                out.append(f"{name}: {'nahráno' if r.status < 300 else f'chyba {r.status}'}")
        await interaction.followup.send("\n".join(out), ephemeral=True)


class DoneSelect(ui.Select):
    def __init__(self):
        # Discord dovolí nejvýš 25 voleb
        super().__init__(placeholder="Který task je hotový?", options=[
            discord.SelectOption(label=f"{t['who']}: {t['what']}"[:100], value=str(i))
            for i, t in enumerate(state["tasks"][:25])])

    async def callback(self, interaction: discord.Interaction):
        i = int(self.values[0])
        if i < len(state["tasks"]):
            done = state["tasks"].pop(i)
            save(state)
            await interaction.response.edit_message(content=f"Hotovo: {done['what']}", view=None)
            await interaction.channel.send(f"Hotovo: **{done['what']}** ({done['who']}), odškrtl {interaction.user.mention}",
                                           allowed_mentions=discord.AllowedMentions.none())
            await repost_board()


class Board(ui.View):
    def __init__(self):
        super().__init__(timeout=None)  # persistentní: tlačítka fungují i po restartu

    @ui.button(label="Přidat task", style=discord.ButtonStyle.primary, custom_id="leon:add")
    async def add(self, interaction: discord.Interaction, _):
        await interaction.response.send_modal(AddTask())

    @ui.button(label="Hotovo", style=discord.ButtonStyle.success, custom_id="leon:done")
    async def done(self, interaction: discord.Interaction, _):
        if not state["tasks"]:
            return await interaction.response.send_message("Žádné tasky.", ephemeral=True)
        view = ui.View(timeout=120)
        view.add_item(DoneSelect())
        await interaction.response.send_message(view=view, ephemeral=True)

    @ui.button(label="Nahrát soubor", style=discord.ButtonStyle.secondary, custom_id="leon:upload")
    async def upload(self, interaction: discord.Interaction, _):
        if not NC_URL:
            return await interaction.response.send_message("Nextcloud není nastavený v .env.", ephemeral=True)
        await interaction.response.send_modal(Upload())

    @ui.button(label="Soubory", style=discord.ButtonStyle.secondary, custom_id="leon:files")
    async def files(self, interaction: discord.Interaction, _):
        if not NC_URL:
            return await interaction.response.send_message("Nextcloud není nastavený v .env.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        body = ('<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:prop>'
                "<oc:fileid/><d:resourcetype/></d:prop></d:propfind>")
        async with http.request("PROPFIND", DAV, data=body, headers={"Depth": "1"}) as r:
            if r.status != 207:
                return await interaction.followup.send(f"Nextcloud vrátil chybu {r.status}.", ephemeral=True)
            root = ET.fromstring(await r.text())
        lines = []
        for resp in root.findall("{DAV:}response")[1:]:  # první položka je složka sama
            name = unquote(resp.findtext("{DAV:}href").rstrip("/").rsplit("/", 1)[-1])
            fid = resp.findtext(".//{http://owncloud.org/ns}fileid")
            is_dir = resp.find(".//{DAV:}collection") is not None
            lines.append(f"[{name}{'/' if is_dir else ''}]({NC_URL}/f/{fid})")
        text = "\n".join(lines[:40]) or "Složka je prázdná."
        if len(lines) > 40:
            text += f"\n… a dalších {len(lines) - 40}"
        await interaction.followup.send(embed=discord.Embed(title=NC_DIR, description=text, color=0x111111),
                                        ephemeral=True)


@tasks.loop(time=dt.time(9, 0, tzinfo=TZ))
async def remind():
    ch = board_channel()
    if ch is None:
        return
    today = dt.datetime.now(TZ).date()
    lines = []
    for t in state["tasks"]:
        note = due_note((dt.date.fromisoformat(t["due"]) - today).days)
        if not note:
            continue
        who = t["who"]
        if "<@" not in who:  # jméno zkusit převést na ping
            try:
                found = await ch.guild.query_members(query=who, limit=1)
                who = found[0].mention if found else who
            except (discord.HTTPException, asyncio.TimeoutError):
                pass
        lines.append(f"{who}: **{t['what']}**, deadline {note}")
    if lines:
        await ch.send("Deadliny:\n" + "\n".join(lines))
        await repost_board()


@tree.command(name="hraj", description="Pustí hudbu ve tvém hlasovém kanálu (název nebo odkaz)")
async def hraj(interaction: discord.Interaction, co: str):
    if not interaction.user.voice:
        return await interaction.response.send_message("Nejdřív se připoj do hlasového kanálu.", ephemeral=True)
    await interaction.response.defer()
    import yt_dlp
    ydl = yt_dlp.YoutubeDL({"format": "bestaudio/best", "noplaylist": True, "default_search": "ytsearch", "quiet": True})
    try:
        info = await asyncio.get_running_loop().run_in_executor(None, lambda: ydl.extract_info(co, download=False))
    except Exception as e:
        return await interaction.followup.send(f"Nenašel jsem to: {str(e)[:150]}")
    if "entries" in info:
        if not info["entries"]:
            return await interaction.followup.send("Nic jsem nenašel.")
        info = info["entries"][0]
    vc = interaction.guild.voice_client
    if vc is None:
        vc = await interaction.user.voice.channel.connect()
    elif vc.channel != interaction.user.voice.channel:
        await vc.move_to(interaction.user.voice.channel)
    if vc.is_playing():
        vc.stop()
    vc.play(discord.FFmpegPCMAudio(
        info["url"], before_options="-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5", options="-vn"))
    await interaction.followup.send(f"Hraju: **{info.get('title', co)}**")


@tree.command(name="stfu", description="Schová nástěnku s tasky")
async def stfu(interaction: discord.Interaction):
    async with board_lock:
        await drop_board()
        state["hidden"] = True
        save(state)
    await interaction.response.send_message("Mlčím. Nástěnku vrátí /tasks.", ephemeral=True)


@tree.command(name="tasks", description="Ukáže nástěnku s tasky v tomhle kanálu")
async def tasks_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    async with board_lock:
        await drop_board()  # ještě ve starém kanálu
        state["board_ch"] = interaction.channel_id
        state["hidden"] = False
    try:
        await repost_board()
    except discord.Forbidden:
        return await interaction.followup.send("Sem nesmím psát.", ephemeral=True)
    await interaction.followup.send("Nástěnka je tady.", ephemeral=True)


MOTIVACE = [
    "Zatímco ty spíš, tvoje konkurence taky spí. Ale ty bys neměl.",
    "Chudoba je rozhodnutí. Bohatství taky. Rozhodni se líp.",
    "Vstávám ve 4 ráno. Ne proto, že musím. Proto, že budík.",
    "Průměrný člověk snídá. Vítěz snídá průměrné lidi.",
    "Únava je jen slabost, která opouští tělo. Nebo chřipka.",
    "Nikdo ti nic nedá. Kromě deadlinu. Ten ti dám já.",
    "Lamborghini si nekoupíš scrollováním. Vizitkami možná.",
    "Bolest je dočasná. Tabulky financí jsou věčné.",
    "Buď lev. Lev neodkládá logo manuál na zítra.",
    "Matrix nechce, abys měl hotový web. Udělej ho.",
    "Disciplína je dělat to, co nechceš, jako bys to chtěl. Třeba tasky nahoře.",
    "Výmluvy nikoho nezajímají. Výsledky taky ne, ale aspoň vypadají líp.",
    "Kafe je pro slabé. Silní pijí kafe dvakrát.",
    "Každý den, kdy nepracuješ na Třešničce, je den, kdy na ní pracuje někdo jiný. Asi Dan.",
    "Neexistuje pondělí. Existuje jen ty a tvoje neschopnost začít.",
    "Spánek je pro lidi, co nemají deadline 14. ledna.",
    "Ostatní mají plán B. Ty nemáš ani plán A. To je svoboda.",
    "Když ti někdo řekne, že to nejde, zeptej se ho, kolik má sledujících.",
    "Peníze nespí. Proto jsou tak protivné.",
    "Jsi průměr pěti lidí, se kterými trávíš čas. Tak si najdi bohatší Discord.",
    "Zóna komfortu je krásné místo. Nic tam neroste. Ani Wi-Fi tam není.",
    "Neříkej, že nemáš čas. Máš stejných 24 hodin jako já, a já jsem bot.",
    "Úspěch je 1 % talent a 99 % posílání souborů ve správném formátu.",
    "Kdo chce, hledá způsob. Kdo nechce, hledá font.",
    "Nečekej na příležitost. Příležitost čeká v kanálu #dulezity.",
    "Vlk nežádá o zpětnou vazbu. Vlk exportuje do PDF.",
    "Dneska to bolí. Zítra to bolí taky. Pozítří máš vizitku.",
    "Tvoje budoucí já ti děkuje. Nebo tě žaluje. Záleží na dnešku.",
    "Miliardáři čtou 50 knih ročně. Ty čteš tohle. Začátek dobrý.",
    "Neprohráváš. Jen sbíráš data o tom, jak se prohrává.",
    "Studená sprcha ti web nedodělá. Ale zkusit to můžeš.",
    "Šampioni se nerodí. Šampioni odškrtávají tasky.",
    "Hustle není sprint ani maraton. Je to schůzka, která mohla být zpráva.",
    "Kdo ráno vstává, ten je ráno vzhůru.",
    "Pochybuješ o sobě? Správně. Teď makej stejně.",
]


@tree.command(name="motivace", description="Dropne motivační moudro")
async def motivace(interaction: discord.Interaction):
    await interaction.response.send_message(f"> {random.choice(MOTIVACE)}")


GH_TOKEN = os.environ.get("GH_TOKEN", "")
GH_REPO = os.environ.get("GH_REPO", "Dfraancc/tresnicka-bots")
GH_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")


@tree.command(name="pristup", description="Pozve tě ke kódu botů na GitHubu (zápis)")
@app_commands.describe(github="Tvoje uživatelské jméno na GitHubu, ne e-mail")
async def pristup(interaction: discord.Interaction, github: str):
    github = github.strip().lstrip("@")
    if not GH_NAME.fullmatch(github):
        return await interaction.response.send_message(
            "To není jméno na GitHubu. Napiš jméno z github.com/<jméno>, e-mail GitHub u osobního repa nebere.", ephemeral=True)
    if not GH_TOKEN:
        return await interaction.response.send_message("Pozvánky nejsou nastavené, chybí GH_TOKEN.", ephemeral=True)
    await interaction.response.defer()
    # vlastní session: ta sdílená posílá heslo k Nextcloudu
    async with aiohttp.ClientSession() as gh, gh.put(
            f"https://api.github.com/repos/{GH_REPO}/collaborators/{github}", json={"permission": "push"},
            headers={"Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json"}) as r:
        status = r.status
    text = {201: f"poslal pozvánku pro `{github}`. Potvrď ji v e-mailu nebo na https://github.com/{GH_REPO}/invitations",
            204: f"`{github}` už přístup má.",
            404: f"uživatel `{github}` na GitHubu není."}.get(status, f"GitHub odpověděl chybou {status}.")
    # veřejně, ať je vidět, kdo si o zápis řekl
    await interaction.followup.send(f"{interaction.user.mention}: {text}", allowed_mentions=discord.AllowedMentions.none())


@tree.command(name="stop", description="Vypne hudbu a odpojí bota")
async def stop(interaction: discord.Interaction):
    if interaction.guild.voice_client:
        await interaction.guild.voice_client.disconnect()
    await interaction.response.send_message("Vypnuto.")


@bot.event
async def setup_hook():
    global http
    http = aiohttp.ClientSession(auth=aiohttp.BasicAuth(NC_USER, NC_PASS) if NC_USER else None)
    bot.add_view(Board())
    await tree.sync()
    remind.start()


@bot.event
async def on_ready():
    if getattr(bot, "started", False):  # on_ready chodí i po reconnectu
        return
    bot.started = True
    try:
        if bot.user.avatar is None and (HERE / "avatar.png").exists():
            await bot.user.edit(avatar=(HERE / "avatar.png").read_bytes())
    except discord.HTTPException as e:
        print("Avatar se nepodařilo nastavit:", e)
    if board_channel() is None:
        print(f"Nenašel jsem kanál začínající na '{BOARD_CHANNEL}'.")
    await repost_board()


@bot.event
async def on_message(message: discord.Message):
    if message.author != bot.user and message.channel == board_channel():
        await repost_board()


if __name__ == "__main__":
    bot.run(os.environ["DISCORD_TOKEN"])
