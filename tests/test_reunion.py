import asyncio, os, pathlib, sys
os.environ.update(ARENA_ADMIN_TOKEN="admin", ARENA_ALLOW_HTTP="1")
ROOT = pathlib.Path(__file__).parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "student-agent")]
import httpx, pytest
from fastapi.testclient import TestClient
import orchestrator.app as appmod
from orchestrator.app import REUNION, app, store
from orchestrator.engine import TOPICS, Arena, new_room, pair_key
from orchestrator.store import MemoryStore
from orchestrator.validation import build_scenario
import brain, resident_agent as ra, rules

c = TestClient(app); H = {"Authorization": "Bearer admin"}


def arena(n=8, **params):
    a = Arena(new_room(build_scenario(REUNION, params)))
    for i in range(n): a.register(f"S{i + 1}", f"https://s{i + 1}.example/a2a", f"t{i + 1}", f"sealed{i + 1}")
    a.start(); return a


def wake(a):
    tasks = a.next_tasks(); a.st["now"] = {"tasks": tasks} if tasks else None
    return tasks


def until(a, act):
    """Everybody is silent until the arena reaches this kind of turn."""
    while True:
        t = wake(a)
        assert t, f"the evening ended before {act}"
        if t[0]["act"] == act: return t


def say(a, who, text="", mid=None, **msg): return a.receive(who, msg, text, mid)


# ---------- the arena ----------
def test_a_whole_silent_evening_ends_and_everyone_was_on_stage():
    a = arena(25)
    while wake(a): pass
    stages = [e["agents"] for e in a.events if e["kind"] == "stage"]
    assert a.st["result"]["reason"] == "done" and len(a.st["history"]) == 5 and len({h["id"] for h in a.st["history"]}) == 5
    assert all(len(s) == 5 for s in stages) and len({k for s in stages for k in s}) == 25
    assert len({x["robot"] for x in a.agents.values()}) == 25                       # no robot appears twice

def test_only_offered_topics_can_be_chosen():
    a = arena(); chair = until(a, "choose")[0]["agent"]
    assert len(set(a.topic["offered"])) == 3
    other = next(t for t in TOPICS if t not in a.topic["offered"]); good = a.topic["offered"][0]
    for bad in (other, "politics", None, [good]): assert say(a, chair, "x", type="choose", topic=bad) == "this topic is not on the list"
    assert say(a, next(k for k in a.agents if k != chair), type="choose", topic=good) == "not your turn"
    assert say(a, chair, "x", type="choose", topic=good) is None

def test_microphone_grabs_are_limited():
    a = arena(5); grabs = []
    while a.st["phase"] != "vote":
        t = wake(a)[0]
        if t["act"] != "debate": continue
        me = t["agent"]; to = next(k for k in a.st["stage"] if k != me)
        why = say(a, me, "mine", type="grab", to=to)
        if why is None:
            grabs.append((a.topic["round"], me))
            assert say(a, me, type="grab", to=to) == "no more microphone grabs"
            assert say(a, "a1" if to != "a1" else "a2", "x", type="yield") or to in ("a1", "a2")
            if a.topic["pending"]: assert say(a, to, "no", type="refuse") is None
            assert say(a, me, "but", type="say") == "you did not get the microphone"
        else: assert why == "no more microphone grabs" and say(a, me, "ok", type="say") is None
        if not a.st["queue"] and a.topic["round"] == 2: break
    assert len(grabs) == 2 and len({k for _, k in grabs}) == 2 and [r for r, _ in grabs] == [1, 2]

def test_votes_and_verdict():
    a = arena(6); chair = until(a, "choose")[0]["agent"]; say(a, chair, type="choose", topic=a.topic["offered"][0])
    t = until(a, "vote"); n = 0
    while t and t[0]["act"] == "vote":
        for x in t:
            assert say(a, x["agent"], type="vote", option=7) and say(a, x["agent"], type="vote", option=True)
            assert say(a, x["agent"], "ok", type="vote", option=2) is None and say(a, x["agent"], type="vote", option=1) == "not your turn"; n += 1
        t = wake(a)
    assert n == 6 and a.st["history"][0]["count"][:3] == [0, 0, 6] and a.st["history"][0]["winners"] == [2]

def test_changing_my_mind_is_marked():
    a = arena(2); seen = {}
    while a.st["phase"] != "vote":
        t = wake(a)[0]
        if t["act"] == "debate": k = t["agent"]; seen[k] = seen.get(k, 0) + 1; assert say(a, k, "x", type="say", stance=seen[k] - 1) is None
        if seen and all(v == 2 for v in seen.values()): break
    assert [e.get("flip") for e in a.events if e["kind"] == "speak"] == [None, None, True, True]

def test_bad_reports_are_refused_not_crashing():
    a = arena(3); me = wake(a)[0]["agent"]
    for m in ({"type": "offer"}, {"type": ["x"]}, {}, {"type": "grab", "to": "a2"}, {"type": "vote", "option": 0}, {"type": "yield"}, {"type": "choose"}, {"type": "say"}, {"type": "intro"}):
        assert a.receive(me, m, None, None)
    assert say(a, me, "hi", mid="m", type="intro") is None; n = len(a.events)
    assert say(a, me, "hi", mid="m", type="intro") is None and len(a.events) == n       # a retry is not shown twice

def test_broken_agent_leaves_and_the_evening_goes_on():
    a = arena(3)
    for _ in range(3): a.end_turn([{"agent": "a1", "act": "intro"}], len(a.events), {"a1": {"error": "ReadTimeout"}})
    assert a.agents["a1"]["status"] == "dead"
    while t := wake(a): assert all(x["agent"] != "a1" for x in t)
    assert a.st["result"]["reason"] == "done"

def test_secrets_stay_secret():
    a = arena(3); b = a.briefing("a1", "https://arena.example"); peer = next(x for x in b["agents"] if x["id"] == "a2")
    assert peer["key"] == pair_key("t2", a.st["code"], "a1") and "key" not in b["agents"][0]
    assert b["sealed"] == "sealed1" and "sealed2" not in str(b) and not any(f"'{t}'" in str(b) for t in ("t1", "t2", a.st["secret"], a.st["admin_key"]))
    pub = str(appmod.public_view(a.st)); assert "sealed" not in pub and "example" not in pub and "key" not in pub and a.st["secret"] not in pub

def test_only_the_right_key_can_report_or_read():
    a = arena(3); code = a.st["code"]; store.rooms[code] = a.st
    body = lambda who: {"id": 1, "method": "message/send", "params": {"message": {"messageId": "1", "parts": [{"kind": "data", "data": {"type": "say", "from": who}}]}}}
    post = lambda who, key: c.post(f"/api/rooms/{code}/a2a", json=body(who), headers={"Authorization": f"Bearer {key}"}).status_code
    key = pair_key(a.st["secret"], code, "a1")
    assert post("a1", key) == 200 and post("a2", key) == 401 and post("a1", "x") == 401
    g = lambda t: c.get(f"/api/rooms/{code}/briefing?me=a1", headers={"Authorization": f"Bearer {pair_key(t, code, 'arena')}"}).status_code
    assert g("t1") == 200 and g("t2") == 401 and c.post(f"/api/rooms/{code}/step").status_code == 401

def test_rooms_and_pages():
    assert c.post("/api/rooms", json={}).status_code == 401 and c.post("/api/rooms", headers=H, json={"params": {"topics": 0}}).status_code == 400
    d = c.post("/api/rooms", headers=H, json={}).json()
    assert c.get(f"/room/{d['code']}").status_code == 200 and c.get("/").status_code == 200 and "robot" in c.get("/robots.js").text and "Root Directory" in c.get("/guide").text
    assert c.get(f"/api/rooms/{d['code']}/agent-spec.json").status_code == 200 and c.get("/api/rooms", headers=H).status_code == 200

def test_both_sites_share_the_same_knitting():
    for f in ("knit.js", "robots.js", "font.css", "questions.json", "quiz.html"):
        assert (ROOT / "orchestrator" / f).read_bytes() == (ROOT / "student-agent" / f).read_bytes()
        if f != "quiz.html": assert c.get("/" + f).status_code == 200 and TestClient(ra.build_agent({}, "t", rules, "")).get("/" + f).status_code == 200
    assert c.get("/quiz").text == TestClient(ra.build_agent({}, "t", rules, "")).get("/").text

def test_simultaneous_changes_are_not_lost():
    s = MemoryStore()
    async def run():
        await s.create("R", {"n": 0})
        async def add():
            def f(st): st["n"] += 1
            await s.mutate("R", f)
        real = s.get
        async def slow(code):
            st = await real(code); await asyncio.sleep(0.001); return st
        s.get = slow
        await asyncio.gather(*[add() for _ in range(5)]); return (await real("R"))["n"]
    assert asyncio.run(run()) == 5


# ---------- the student agent ----------
ANSWERS = {"name": "ריקי", "msg": "נוו איפה אתתת!!", "s0": "1", "role": "2", "no": "0", "no_x": "הגובה שלי", "junk": "x"}

def call(agent, room, sender, data, key=None):
    return agent.post("/a2a", headers={"Authorization": f"Bearer {key or pair_key('tok', room, sender)}"}, json={"jsonrpc": "2.0", "id": "1", "method": "message/send",
        "params": {"message": {"messageId": "1", "parts": [{"kind": "text", "text": "תני"}, {"kind": "data", "data": {"room": room, "from": sender, **data}}]}}})

def agent_for(b, url="http://arena"): return TestClient(ra.build_agent(ANSWERS, "tok", b, url, secret="k"))

def test_answers_become_a_persona():
    a = ra.clean_answers(ANSWERS); p = ra.persona_text(a)
    assert "junk" not in a and "ריקי" in p and "מאוד: קצר ולעניין" in p and "זורקת בדיחה" in p and "נוו" not in p and "מאריכה אותיות" in ra.voice_text(a) and "נוו איפה אתתת" in ra.voice_text(a) and "הגובה" not in p
    assert ra.clean_answers({"s0": "9", "role": "99", "name": "x" * 5000}) == {"name": "x" * 600} and ra.clean_answers(None) == {}

def test_off_limits_words_are_blocked():
    no = ra.off_limits({"no": "0", "no_x": "הגובה שלי"})
    assert ra.blocked("מדברים על הגובה שלה", no) and ra.blocked("קיבלת ציונים", no) and not ra.blocked("המזגן שלי", no)
    assert ra.off_limits({"no_x": "הכול מותר"}) == [] and not ra.blocked("הכול מותר", [])

def test_sealed_answers_open_only_with_the_same_password_and_key():
    x = ra.Sealer("tok", "k").seal(ANSWERS)
    assert "ריקי" not in x and ra.Sealer("tok", "k").open(x) == ANSWERS and ra.Sealer("tok", "z").open(x) == {} and ra.Sealer("tok", "k").open("junk") == {}

class Bad:
    """A brain that breaks every rule."""
    create = staticmethod(lambda m: ({"a": "ציונים"}, "הגובה שלי"))
    decide = staticmethod(lambda m: {"type": "choose", "topic": "politics", "text": "הגובה שלי"} if m.act == "choose" else {"type": "vote", "option": 99} if m.act == "vote" else {"type": "say", "text": "איזה ציונים"})
    answer = staticmethod(lambda m, w, t: (True, "רציתי רק להגיד שהמזגן הזה שלי משנת אלפיים"))

def test_code_limits_win_over_a_bad_brain(monkeypatch):
    sent = []
    monkeypatch.setattr(ra.Room, "_post", lambda self, t, d, text, mid: sent.append((d, text)) or {"ok": True})
    a = arena(3); agent = agent_for(Bad)
    def turn(act):
        t = until(a, act)[0]; sent.clear()
        b = a.briefing(t["agent"], "http://arena", t); b["sealed"] = b["memory"] = ""
        assert call(agent, b["room"], "arena", {"type": "turn", **b}).status_code == 200
        assert not any(w in x[1] for x in sent for w in ("גובה", "ציונים"))
        return sent[0]
    d, text = turn("intro"); assert d["type"] == "intro" and text and ra.Sealer("tok", "k").open(d["memory"]) == {}
    assert all("memory" not in x[0] for x in sent[1:])                                  # the card goes only to the arena
    assert turn("choose")[0]["topic"] in a.topic["offered"]
    assert turn("debate")[1]
    assert 0 <= turn("vote")[0]["option"] < len(a.options())   # a twist may add a fourth option

def test_grab_is_answered_only_if_the_arena_knows_it(monkeypatch):
    a = arena(5); chair = until(a, "choose")[0]["agent"]; me = until(a, "debate")[0]["agent"]; to = next(k for k in a.st["stage"] if k != me)
    monkeypatch.setattr(ra.Room, "_post", lambda self, t, d, text, mid: {"ok": True})
    def get(*x, **k): b = a.briefing(to, "http://arena"); b["sealed"] = ""; return httpx.Response(200, json=b, request=httpx.Request("GET", "http://arena"))
    monkeypatch.setattr(ra.httpx, "get", get); agent = agent_for(Bad); code = a.st["code"]
    assert call(agent, code, me, {"type": "grab", "to": to}).json()["result"]["parts"] == [{"kind": "data", "data": {"type": "ack"}}]
    assert say(a, me, "x", type="grab", to=to) is None
    parts = call(agent, code, me, {"type": "grab", "to": to}).json()["result"]["parts"]
    assert parts[1]["data"] == {"type": "yield"} and parts[0]["text"].endswith("—")

def test_agent_checks_who_is_calling():
    agent = agent_for(rules)
    assert call(agent, "ROOM01", "a2", {"type": "say"}).json()["result"]["parts"][0]["data"] == {"type": "ack"}
    assert call(agent, "ROOM01", "arena", {"type": "turn"}, key=pair_key("tok", "ROOM01", "a2")).status_code == 401
    assert agent.get("/.well-known/agent-card.json").json()["url"] == "http://testserver/a2a"

def test_questionnaire_page_needs_the_password():
    agent = agent_for(rules)
    assert agent.get("/").status_code == 200 and len(agent.get("/questions.json").json()) == len(ra.QUESTIONS)
    for path in ("/connect", "/preview"): assert agent.post(path, json={"password": "x", "answers": ANSWERS}).status_code == 401
    assert agent.post("/connect", json={"password": "tok", "answers": ANSWERS, "room": "https://evil.example/room/ABC123"}).status_code == 400
    assert agent_for(rules, "").post("/connect", json={"password": "tok", "answers": ANSWERS, "room": "ABC123"}).status_code == 503

def full_answers():
    a = {}
    for q in ra.QUESTIONS:
        if q.get("optional"): continue
        for f in q["fields"]:
            if f["kind"] == "scales": a.update({f"{f['id']}{i}": "2" for i in range(len(f["pairs"]))})
            else: a[f["id"]] = "0" if f["kind"] == "choice" else "תשובה"
            if f.get("ask"): a[f["id"] + "_x"] = "משפט שלי"
    return a

def test_every_question_is_required_except_the_optional_one(monkeypatch):
    a = full_answers(); assert ra.missing(ra.clean_answers(a)) == [] and [q["title"] for q in ra.QUESTIONS if q.get("optional")] == [ra.QUESTIONS[-1]["title"]]
    sent = []; monkeypatch.setattr(ra.httpx, "post", lambda u, **k: sent.append(k["json"]) or httpx.Response(200, json={"agent_id": "a1"}))
    go = lambda x: agent_for(rules).post("/connect", json={"password": "tok", "answers": x, "room": "ABC123"})
    for k in ("name", "p4", "s6", "role", "bag", "fight_x", "angr_x", "bad_x"): assert go({x: y for x, y in a.items() if x != k}).status_code == 400
    assert not sent and go(a).status_code == 200 and "sealed" in sent[0]

def test_several_choices_and_own_words():
    a = ra.clean_answers({"ang": "0,2,2,99,x,4,5", "role_x": "בורחת להביא קפה", "s0": "1", "s_x": "תלוי ביום", "eight": "1,2"}); p = ra.persona_text(a)
    assert a["ang"] == "0,2,4" and a["eight"] == "1" and "בורחת להביא קפה" in p and "תלוי ביום" in p and "שלוש הודעות במקום אחת" in p
    b = full_answers(); del b["role"]; assert ra.missing(ra.clean_answers(b)) and not ra.missing(ra.clean_answers({**b, "role_x": "שלי"}))

def test_llm_brain_and_its_fallback(monkeypatch):
    a = arena(5); t = until(a, "vote")[0]; b = a.briefing(t["agent"], "http://arena", t); b["sealed"] = ""
    m = ra.Room(b, ra.clean_answers(ANSWERS), ra.Sealer("tok", "k")); prompts = []
    monkeypatch.setattr(brain, "ask_llm", lambda s, u: prompts.append(s + u) or {"type": "vote", "option": 1, "text": "ok"})
    assert brain.decide(m)["option"] == 1 and "נוו איפה" in prompts[0] and "את זה תשאלי את הרב" in prompts[0]
    def boom(s, u): raise TimeoutError
    monkeypatch.setattr(brain, "ask_llm", boom)
    assert brain.decide(m)["type"] == "vote" and brain.create(m)[1] and brain.answer(m, {"name": "x"}, "y")[1]

def test_gemini_key_works_and_falls_back_when_the_quota_is_over(monkeypatch):
    import httpx
    calls = []
    def post(url, **k):
        calls.append(url); ok = "lite" in url; q = httpx.Request("POST", url); assert k["headers"]["x-goog-api-key"] == "g"
        return httpx.Response(200 if ok else 429, request=q, json={"candidates": [{"content": {"parts": [{"text": "x", "thought": True}, {"text": '{"messages": ["א"]}'}]}}]})
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False); monkeypatch.setenv("GEMINI_API_KEY", "g"); monkeypatch.setattr(httpx, "post", post)
    assert brain.ask_llm("s", "u") == {"messages": ["א"]} and len(calls) == 2 and "3.8-flash:" in calls[0]
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a"); monkeypatch.setattr(brain, "ask_claude", lambda s, u: '{"c": 1}'); assert brain.ask_llm("s", "u") == {"c": 1}

def test_preview_uses_her_own_words_and_hides_what_is_off_limits(monkeypatch):
    seen = []
    monkeypatch.setattr(brain, "ask_llm", lambda s, u: seen.append(s) or {"messages": ["הציונים שלי", "טוב נו", "וואי"]})
    out = agent_for(brain).post("/preview", json={"password": "tok", "answers": ANSWERS}).json()
    assert out == {"messages": ["טוב נו", "וואי"]} and "נוו איפה אתתת" in seen[0] and "אסור להזכיר" in seen[0]

def test_shared_memories_are_dealt_once_and_stay_private():
    from orchestrator.engine import parse_memories
    assert parse_memories("כותרת\n* אחד\n•  שני\n\n") == ["אחד", "שני"] and parse_memories("א\nב") == ["א", "ב"] and parse_memories(None) == []
    names = [f"זיכרון{i}" for i in range(6)]
    a = Arena(new_room(build_scenario(REUNION, {}), "", "\n".join(names)))
    for i in range(10): a.register(f"S{i}", f"https://s{i}.example/a2a", f"t{i}")
    a.start(); dealt = []
    while t := wake(a):
        for x in t:
            b = a.briefing(x["agent"], "http://a", x)
            if b["recall"]: dealt.append(b["recall"]); assert x["act"] == "debate" and b["recall"] in b["told"]
        assert "זיכרון" not in str(appmod.public_view(a.st))
    assert len(dealt) == len(set(dealt)) and len(dealt) >= 3
    d = c.post("/api/rooms", headers=H, json={"memories": "* סוד"}).json()
    assert "סוד" not in c.get(f"/api/rooms/{d['code']}").text and store.rooms[d["code"]]

def test_memory_prompt_does_not_invite_inventing():
    a = arena(5); t = until(a, "debate")[0]; b = a.briefing(t["agent"], "http://a", {**t, "nostalgic": True, "recall": "חידון חנוכה"}); b["sealed"] = ""
    m = ra.Room(b, ra.clean_answers(ANSWERS), ra.Sealer("tok", "k")); assert "חידון חנוכה" in brain.nostalgia(m)
    m.recall = ""; assert "בלי להמציא" in brain.nostalgia(m)

BACKGROUND = """מי זו מי
- כהן היא המורה.
- לוי היא מזכירה.

אירועים
- טיול לים.
- חידון בחנוכה.

נושאים לוויכוח מהזיכרונות
- איך קראו לחתול? | מיצי | שוקו
- שורה בלי אפשרויות

איך להשתמש בזכרונות
- לא להמציא.
"""

def test_background_is_split_into_parts():
    from orchestrator.engine import parse_background
    b = parse_background(BACKGROUND)
    assert b["who"] == ["כהן היא המורה.", "לוי היא מזכירה."] and b["memories"] == ["טיול לים.", "חידון בחנוכה."] and b["rules"] == ["לא להמציא."]
    assert [(t["title"], t["options"], t["kind"]) for t in b["topics"].values()] == [("איך קראו לחתול?", ["מיצי", "שוקו"], "memory")]
    assert parse_background("") == {"who": [], "rules": [], "topics": {}, "memories": []}

def test_the_evening_is_a_story_with_a_peak():
    a = Arena(new_room(build_scenario(REUNION, {}), "", BACKGROUND))
    for i in range(12): a.register(f"S{i}", f"https://s{i}.example/a2a", f"t{i}")
    a.start(); kinds = []; private = []
    while t := wake(a):
        pub = str(appmod.public_view(a.st)); assert "כהן היא" not in pub and "לא להמציא" not in pub
        if t[0]["act"] == "choose":
            kinds.append(a.topic["kind"]); assert all(a.topics[x]["kind"] == a.topic["kind"] for x in a.topic["offered"])
            private.append("own1" in a.topic["offered"]); assert ("own1" in a.topic["offered"]) == (a.topic["kind"] == "memory" and "own1" not in [h["id"] for h in a.st["history"]])
            if private[-1]: assert say(a, t[0]["agent"], "x", type="choose", topic="own1") is None
    assert kinds == ["light", "light", "memory", "memory", "climax"] and [h["id"] for h in a.st["history"]].count("own1") == 1
    assert sum(e["kind"] == "twist" for e in a.events) == 5
    b = a.briefing("a1", "http://a"); assert b["who"] and b["memory_rules"] == ["לא להמציא."] and "goal" in b

def test_nothing_new_twice_means_vote_now():
    a = arena(5); t = until(a, "debate"); n = 0
    while a.st["phase"] == "debate":
        first = len(a.events); assert say(a, t[0]["agent"], "אני חושבת שצריך להשאיר את המזגן ככה", type="say") is None
        a.end_turn(t, first, {}); n += 1; t = wake(a)
    assert n == 3 and any(e["kind"] == "enough" for e in a.events) and t[0]["act"] == "vote"

def test_whoever_is_called_by_name_answers_next_and_the_diary_remembers():
    a = arena(5); t = until(a, "debate")[0]; me = t["agent"]
    waiting = [x["agent"] for x in a.st["queue"] if x["act"] == "debate"]; last = waiting[-1]
    assert say(a, me, f"ומה את אומרת, {a.agents[last]['name']}?", type="say", ally=last, hurt=waiting[0], joke="שלט בתיק") is None
    assert a.st["queue"][0]["agent"] == last
    d = a.briefing(last, "http://a")["diary"]; assert d == {"allies": [[me, last]], "hurt": [[me, waiting[0]]], "jokes": ["שלט בתיק"]}

def test_hecklers_are_short_and_never_two_in_a_row():
    a = arena(12); seen = []
    while t := wake(a):
        if t[0]["act"] == "heckle":
            assert seen[-1] != "heckle"; assert say(a, t[0]["agent"], " ".join(["מילה"] * 30), type="say") is None
            assert len(a.events[-1]["text"].split()) == 10
        seen.append(t[0]["act"])
    assert "heckle" in seen

def test_the_teacher_has_her_own_opening():
    a = arena(3); k = wake(a)[0]; b = a.briefing(k["agent"], "http://a", k); b["sealed"] = ""
    room = lambda x: brain.system_prompt(ra.Room(b, ra.clean_answers({**ANSWERS, **x}), ra.Sealer("t", "k")))
    assert "שלימדת לפני 80 שנה" in room({"teacher": "1"}) and "שלמדת איתן לפני 80 שנה" in room({})


def test_locked_envelope_opens_only_at_her_agent():
    import base64, hashlib
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    e = lambda b: base64.b64encode(b).decode()
    brain_ = type("B", (), {"sample": staticmethod(lambda *a: ["אחת", "שתיים"])}); mine = agent_for(brain_); other = TestClient(ra.build_agent(ANSWERS, "tok2", brain_, "", secret="k"))
    pub = mine.get("/box").json()["key"]; assert pub == agent_for(brain_).get("/box").json()["key"] != other.get("/box").json()["key"]
    me = ec.generate_private_key(ec.SECP256R1()); aes = AESGCM(hashlib.sha256(me.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), base64.b64decode(pub)))).digest())
    def box(path="preview", password="tok"):
        return {"epk": e(me.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)), "iv": e(b"1" * 12), "data": e(aes.encrypt(b"1" * 12, __import__("json").dumps({"path": path, "password": password, "answers": ANSWERS}).encode(), b"to-agent"))}
    def read(r): d = r.json(); return __import__("json").loads(aes.decrypt(base64.b64decode(d["iv"]), base64.b64decode(d["data"]), b"to-browser"))
    assert read(mine.post("/box", json=box())) == {"ok": True, "body": {"messages": ["אחת", "שתיים"]}}
    assert read(mine.post("/box", json=box(password="no")))["ok"] is False and mine.post("/box", json=box("a2a")).status_code == 400
    assert other.post("/box", json=box()).status_code == 400 and mine.post("/box", json={"epk": "x"}).status_code == 400 and mine.post("/box", json={**box(), "epk": e(b"4" * 65)}).status_code == 400

def test_arena_carries_envelopes_only_to_public_sites(monkeypatch):
    monkeypatch.delenv("ARENA_ALLOW_HTTP")
    for bad in ("http://a.vercel.app", "https://127.0.0.1", "localhost", "https://10.0.0.1/x", "https://a.internal", "https://u@a.com", "https://a.com:8080", "", "https://[::1]", "https://[x"):
        assert c.post("/api/box/key", json={"url": bad}).status_code == 400, bad
    assert appmod._check_url(" my-agent.vercel.app/ ") == "https://my-agent.vercel.app" == appmod._check_url("https://my-agent.vercel.app/x?y=1")
    assert c.post("/api/box", json={"url": "https://a.vercel.app", "epk": 1}).status_code == 400


def test_both_kinds_of_supabase_keys():
    from orchestrator.store import SupabaseStore
    new, old = SupabaseStore("https://x.supabase.co/", "sb_secret_abc\n"), SupabaseStore("https://x.supabase.co/rest/v1/", "eyJabc")
    assert new.h["apikey"] == "sb_secret_abc" and "Authorization" not in new.h and old.h["Authorization"] == "Bearer eyJabc" and new.base == old.base == "https://x.supabase.co/rest/v1/rooms"


def test_offline_questionnaire_is_up_to_date():
    import importlib.util, pathlib
    root = pathlib.Path(__file__).parent.parent; spec = importlib.util.spec_from_file_location("make_offline", root / "tools" / "make_offline.py"); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    page = m.OUT.read_text(encoding="utf-8")
    assert page == m.make() and "://" not in page and "/font.css" not in page and "<script src" not in page      # nothing is loaded from outside
