"""One small model call per turn decides what to look up first, replacing the word lists the weather and web-search
skills used. (Modules starting with "_" are helpers, not skills.)

The model (thinking off) rarely calls its lookup tools by itself (0 of 24 turns for weather, 2026-12-02), so the
assistant fetches first when it is needed. Word lists missed new phrasings and fired on the wrong ones; the model
reads the conversation. Measured 2026-12-02 (tools/weather_router_test.py, tools/search_router_test.py): 100% right
on 45 cases each, median 0.3 s, where the word lists were 78% and 71%.
The decision is made once per turn and shared: `decide(turn)` returns it, or None if the model could not be reached."""
CONTEXT_MESSAGES = 6
MUSIC = ["none", "play", "louder", "quieter", "next", "stop", "what"]
SCHEMA = {"type": "object",
          "properties": {"needs_weather": {"type": "boolean"}, "days": {"type": "integer"}, "place": {"type": "string"},
                         "needs_web": {"type": "boolean"}, "needs_device_status": {"type": "boolean"},
                         "music": {"type": "string", "enum": MUSIC}, "music_kind": {"type": "string"}},
          "required": ["needs_weather", "days", "place", "needs_web", "needs_device_status", "music", "music_kind"]}
PROMPT = ("A voice assistant can look up the weather and search the internet. Decide what the user's LAST message "
          "needs. Use the earlier messages for context.\n"
          "needs_weather: true if answering needs the current weather or forecast. A follow-up such as \"and tomorrow?\" "
          "or \"which direction?\" after a weather answer is about the weather, and so is a question about whether "
          "conditions suit an activity or clothing. days: 1 for now or today, 2 if tomorrow is involved, up to 7 for a "
          "week or weekend. place: a city only if the user names one, otherwise an empty string.\n"
          "needs_web: true if answering correctly needs the internet right now to fetch a fact: things that change or that the assistant cannot "
          "know (news, sports results, prices, opening hours, recent releases, who currently holds a job, anything "
          "happening now). A follow-up to a news or sports answer needs it. It is false for small talk (even if it "
          "mentions today), questions about the assistant itself as a device (that is needs_device_status), maths, instructions for fixing, repairing, cooking or making something, general knowledge, timers, music, reminders, the weather (that is "
          "needs_weather), the home's sensors, or what the assistant knows about the user. A request to watch, track, "
          "start or stop watching something is never needs_web, even when it mentions a price or how often to check: "
          "the watch feature does its own lookups.\n"
          "needs_device_status: true if the user asks about the assistant itself as a device: its firmware, version "
          "or updates, Wi-Fi, signal or connection, uptime or restarts, how well it hears, whether it is working "
          "properly, a status report or a diagnostic. False for small talk such as \"how are you?\".\n"
          "music: what the last message asks the music player to do, if anything. play: start music (music_kind: the "
          "genre, decade, artist or station words, e.g. \"80s\", \"jazz\", \"pink floyd\"; speech recognition may "
          "garble the word play, e.g. \"clay pink floyd\"). louder: the user wants it turned up or can't hear it well. "
          "quieter: the user wants it turned down or finds it too loud (a complaint about loudness means quieter). "
          "next: a different station, or the user dislikes what is on. stop. what: what is playing. These are only "
          "about the music, never about lights or other devices. While music is playing, a short or garbled request "
          "(\"up.\", \"skip\") is almost always about the music. none "
          "for everything else, including questions about songs, bands or music facts that don't ask to play, and "
          "timers, reminders or notes that mention music. music_kind is empty unless music is play.\n"
          "{music}\n\n"
          "Conversation so far:\n{context}\n\nLast message from the user: {text}\n\n"
          "Reply with compact JSON on one line.")  # pretty-printed JSON doubled the output: +0.4 s a turn (2026-12-07)


def context(history):
    """The last few spoken messages (no tool output), oldest first."""
    lines = [f"{m['role']}: {m['content']}" for m in history
             if m["role"] in ("user", "assistant") and m.get("content")]
    return "\n".join(lines[-CONTEXT_MESSAGES:]) or "(none)"


def ask(llm, history, text, music=None):
    """The model's decision as a dict: needs_weather, days (1-7), place, needs_web, needs_device_status, music,
    music_kind. `music`: None when this device has no music player (music is then always "none"), "" when nothing is
    playing, else the station playing."""
    state = ("This device can't play music." if music is None else
             f"Music playing now: {music}." if music else "No music is playing now.")
    r = llm.json(PROMPT.format(context=context(history), text=text, music=state), SCHEMA, max_tokens=100, timeout=30)
    action = r.get("music") if r.get("music") in MUSIC and music is not None else "none"
    return {"needs_weather": bool(r.get("needs_weather")), "days": max(1, min(int(r.get("days") or 1), 7)),
            "place": (r.get("place") or "").strip(), "needs_web": bool(r.get("needs_web")),
            "needs_device_status": bool(r.get("needs_device_status")), "music": action,
            "music_kind": (r.get("music_kind") or "").strip() if action == "play" else ""}


def warm(llm):
    """Make the router's fixed opening resumable (see LLM.warm_prefix): its prompt read drops 0.48 s -> 0.15 s."""
    llm.warm_prefix(PROMPT.split("{music}")[0])


def decide(turn):
    """Once per turn (cached on it): ask(...) for this turn's message, or None if the model could not be reached."""
    if not hasattr(turn, "decision"):
        try:
            player = turn.assistant.ctx.player(turn.source)
            music = None if player is None else (player.now or "") if player.playing else ""
            turn.decision = ask(turn.assistant.llm, turn.conversation.history[:-1], turn.text, music)  # last = this question
        except Exception as e:
            turn.assistant.log(f"[route: could not decide what to look up: {e}]")
            turn.decision = None
    return turn.decision
