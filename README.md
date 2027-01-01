# Třešnička bots

Dva Discord boti pro náš server.

- **Leon Green** (`bot.py`): nástěnka tasků dole v kanálu, připomínky deadlinů, nahrávání souborů na Nextcloud, hudba. Příkazy `/tasks`, `/stfu`, `/motivace`, `/pristup`, `/hraj`, `/stop`.
- **Theo Li** (`theo.py`): nástěnka zásilek se stavem z Packety.

## Spuštění

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # doplň tokeny
.venv/bin/python bot.py
.venv/bin/python theo.py
```

Hudba potřebuje `ffmpeg` a `libopus`.

## Úpravy

Hlášky pro `/motivace` jsou v `bot.py` v seznamu `MOTIVACE`. Pošli pull request. Před ním pusť testy:

```bash
.venv/bin/python test_bot.py && .venv/bin/python test_theo.py
```

Změna na GitHubu se na server nenasadí sama.
