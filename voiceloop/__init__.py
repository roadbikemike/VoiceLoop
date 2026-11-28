"""VoiceLoop: a local voice assistant.

Layout (see README "Architecture"):
    config.py     settings (defaults < config.toml < environment variables)
    db.py         one SQLite file for everything kept (notes, timers, conversations)
    llm.py        Ollama client
    core.py       Assistant: text in -> reply out. No audio. Every front end calls this.
    base.py       Skill / Tool / Notice / Context: what a skill is given and must provide
    skills/       one file per capability (memory, timers, weather, web search)
    speech/       Whisper and Kokoro on plain audio arrays (no devices)
    frontends/    headset (today's voice loop), chat (typed); later a device WebSocket server
    cli.py        review and fix stored data from a terminal
"""
import os

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # project folder
