"""One small model call per turn decides what to look up first, replacing the word lists the weather and web-search
skills used. (Modules starting with "_" are helpers, not skills.)

The model (thinking off) rarely calls its lookup tools by itself (0 of 24 turns for weather, 2026-12-02), so the
assistant fetches first when it is needed. Word lists missed new phrasings and fired on the wrong ones; the model
reads the conversation. Measured 2026-12-02 (tools/weather_router_test.py, tools/search_router_test.py): 100% right
on 45 cases each, median 0.3 s, where the word lists were 78% and 71%.
The decision is made once per turn and shared: `decide(turn)` returns it, or None if the model could not be reached."""
CONTEXT_MESSAGES = 6
SCHEMA = {"type": "object",
          "properties": {"needs_weather": {"type": "boolean"}, "days": {"type": "integer"}, "place": {"type": "string"},
                         "needs_web": {"type": "boolean"}, "needs_device_status": {"type": "boolean"}},
          "required": ["needs_weather", "days", "place", "needs_web", "needs_device_status"]}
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
          "needs_weather), the home's sensors, any request to watch, track, start or stop watching something (even when it mentions a "
          "price: the watch feature does its own lookups), or what the assistant knows about the user.\n"
          "needs_device_status: true if the user asks about the assistant itself as a device: its firmware, version "
          "or updates, Wi-Fi, signal or connection, uptime or restarts, how well it hears, whether it is working "
          "properly, a status report or a diagnostic. False for small talk such as \"how are you?\".\n\n"
          "Conversation so far:\n{context}\n\nLast message from the user: {text}")


def context(history):
    """The last few spoken messages (no tool output), oldest first."""
    lines = [f"{m['role']}: {m['content']}" for m in history
             if m["role"] in ("user", "assistant") and m.get("content")]
    return "\n".join(lines[-CONTEXT_MESSAGES:]) or "(none)"


def ask(llm, history, text):
    """The model's decision as a dict: needs_weather, days (1-7), place, needs_web."""
    r = llm.json(PROMPT.format(context=context(history), text=text), SCHEMA, max_tokens=80, timeout=30)
    return {"needs_weather": bool(r.get("needs_weather")), "days": max(1, min(int(r.get("days") or 1), 7)),
            "place": (r.get("place") or "").strip(), "needs_web": bool(r.get("needs_web")),
            "needs_device_status": bool(r.get("needs_device_status"))}


def decide(turn):
    """Once per turn (cached on it): ask(...) for this turn's message, or None if the model could not be reached."""
    if not hasattr(turn, "decision"):
        try:
            turn.decision = ask(turn.assistant.llm, turn.conversation.history[:-1], turn.text)  # last entry = this question
        except Exception as e:
            turn.assistant.log(f"[route: could not decide what to look up: {e}]")
            turn.decision = None
    return turn.decision
