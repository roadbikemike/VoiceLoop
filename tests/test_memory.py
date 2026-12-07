"""Memory skill: storage rules, change history and undo (offline), and the fact extractor (--live)."""
import pytest

from voiceloop.llm import LLM
from voiceloop.skills.memory import Memory, explicit_request


@pytest.fixture
def mem(ctx):
    return Memory(ctx)


def texts(mem):
    return [f["text"] for f in mem.facts()]


def test_add_and_duplicates(mem):
    assert mem.add("Sam's wife is Robin", "family")[0] == "added"
    assert mem.add("Sam's wife is Robin.", "family")[0] == "duplicate"
    assert mem.add("Robin is Sam's wife", "family")[0] == "duplicate"
    assert mem.add("Sam's son is Leo", "family")[0] == "added"
    assert mem.add("Sam's son Leo plays soccer", "family")[0] == "added"  # new detail is not a duplicate
    assert mem.add("  ")[0] == "empty"


def test_replace_and_category_fallback(mem):
    mem.add("Sam lives in Portland", "you")
    assert mem.add("Sam lives in Seattle", "you", replaces="Sam lives in Portland")[0] == "added"
    assert not any("Portland" in t for t in texts(mem))
    mem.add("Sam likes tea", "nonsense")
    assert mem.facts()[-1]["category"] == "other"


def test_cut_off_note_is_folded(mem):
    mem.add("Sam's son is Leo", "family")
    mem.add("Sam has a daughter", "family", heard="a son Leo, a daughter...")
    mem.add("Sam has a daughter named Maya", "family", heard="a son Leo, a daughter... / Maya.")
    assert "Sam has a daughter" not in texts(mem) and "Sam's son is Leo" in texts(mem)


def test_forget_and_undo(mem):
    mem.add("Sam's son Leo plays soccer", "family")
    mem.add("Sam likes tea", "preferences")
    assert mem.forget("Leo soccer") == ["Sam's son Leo plays soccer"]
    assert mem.forget("zebra") == []
    assert "Sam's son Leo plays soccer" not in texts(mem)
    assert mem.undo().startswith("Undid: forget")
    assert "Sam's son Leo plays soccer" in texts(mem)
    assert mem.undo().startswith("Undid: add 'Sam likes tea'")
    assert "Sam likes tea" not in texts(mem)


def test_undo_reverts_a_whole_change(mem):
    mem.add("Sam lives in Portland", "you")
    mem.add("Sam lives in Seattle", "you", replaces="Sam lives in Portland")
    mem.undo()  # one change = the replace + the add
    assert texts(mem) == ["Sam lives in Portland"]


def test_history_records_everything(mem):
    mem.add("Sam likes tea", "preferences")
    mem.forget("tea")
    assert [e["action"] for e in mem.history()] == ["forget", "add"]


def test_limit_trims_oldest(mem, ctx):
    ctx.settings.memory_max = 2
    for t in ["Sam likes tea", "Sam rides mountain bikes", "Sam's dog is Max"]:
        mem.add(t)
    assert texts(mem) == ["Sam rides mountain bikes", "Sam's dog is Max"]


def test_prompt_grouped_and_capped(mem, ctx):
    mem.add("Sam's wife is Robin", "family")
    mem.add("Sam lives in Portland", "you")
    p = mem.prompt()
    assert "Family and people:" in p and "About the user:" in p
    ctx.settings.memory_prompt_chars = 50
    assert len(mem.prompt()) < 400


def test_explicit_request_detection():
    assert explicit_request("Can you note that I have a son named Leo")
    assert explicit_request("Please remember my wife is Robin")
    assert explicit_request("Forget my old address")
    assert explicit_request("Can you remember my wife's name?") is None
    assert explicit_request("What's the weather?") is None


def test_questions_are_not_learned_from(mem, ctx):
    from voiceloop.skills.memory import is_question
    assert is_question("what are my kids names?") and is_question("Do I have a dog") and is_question("Tell me a joke")
    assert not is_question("I have a dog named Biscuit.") and not is_question("Maya.")
    calls = []
    ctx.llm.json_reply = lambda p: calls.append(p) or {"facts": [{"fact": "The user has children",
                                                                  "category": "family", "replaces": ""}]}
    conv = type("C", (), {"user_texts": lambda self: ["what's the weather in Denver?", "what are my kids names?"]})()
    turn = type("T", (), {"conversation": conv})()
    reply = type("R", (), {"handled_by": "llm"})()
    mem.after_turn(turn, reply)
    assert calls == [] and mem.facts() == []


def test_explicit_save_uses_extractor(mem, ctx):
    ctx.llm.json_reply = {"facts": [{"fact": "Sam's wife is Robin", "category": "family", "replaces": ""}]}

    class T:  # a minimal turn
        text, source = "Please remember my wife is Robin", "chat"
        conversation = type("C", (), {"user_texts": lambda self: ["Please remember my wife is Robin"]})()

    assert mem.commands(T()) == "Got it, I'll remember that."
    assert mem.commands(T()) == "I already knew that."
    assert mem.facts()[0]["source"] == "told"


def test_explicit_save_survives_extractor_failure(mem, ctx):
    def boom(prompt):
        raise TimeoutError("ollama busy")
    ctx.llm.json_reply = boom
    assert mem.learn(["remember the spare key is under the blue pot"], explicit=True)[0][0] == "added"


# ---------- live: the real extractor ----------
LIVE = [
    (["Can you note that I have a son named Leo, a daughter named...", "Maya."], True, ["leo", "maya"]),
    (["My wife's name is Robin."], True, ["robin"]),
    (["I live in Portland, Oregon."], True, ["portland"]),
    (["I'm mostly a mountain biker and I hate road riding."], True, ["mountain"]),
    (["What's the weather in Portland, Oregon today?"], False, []),
    (["What's my name?"], False, []),
    (["What are my kids' names?"], False, []),
    (["Who won the Super Bowl?"], False, []),
    (["I'm making pasta tonight."], False, []),
    (["Thank you."], False, []),
    (["Yes."], False, []),
    (["Tell me a joke about cats."], False, []),
]


@pytest.fixture
def live_mem(ctx, live_model):
    ctx.llm = LLM(live_model)
    return Memory(ctx)


@pytest.mark.live
@pytest.mark.parametrize("said,should,must", LIVE)
def test_extract(live_mem, said, should, must):
    found = live_mem.extract(said)
    text = " ".join(f["fact"] for f in found).lower()
    assert bool(found) == should, found
    assert all(m in text for m in must), found


@pytest.mark.live
def test_extract_explicit_correction_and_known(live_mem):
    found = live_mem.extract(["Remember that the spare key is under the blue pot."], explicit=True)
    assert any("key" in f["fact"].lower() for f in found)
    live_mem.add("Sam lives in Portland, Oregon", "you")
    found = live_mem.extract(["Actually I moved, I live in Seattle now."])
    assert any("portland" in f["replaces"].lower() for f in found)
    live_mem.add("Sam's wife is Robin", "family")
    found = live_mem.extract(["My wife's name is Robin."])
    assert not found or all(live_mem.add(f["fact"])[0] == "duplicate" for f in found)


def test_fragments_are_not_learned_from_unless_they_finish_a_cut_off_sentence():
    """Live 2026-12-06: "play classic rock. / Dhali" became a dog named Dhali, "Status report. / Jervis." a son."""
    from voiceloop.skills.memory import fragment
    assert fragment(["play classic rock.", "Dhali"])
    assert fragment(["Status report.", "Jervis."])
    assert fragment(["Jervis."])
    assert not fragment(["Can you note that I have a son named Jacob, a daughter named...", "Lauren."])
    assert not fragment(["What time is it?", "We also have a dog named Harley."])
