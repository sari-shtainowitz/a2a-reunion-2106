"""A2A plumbing of a resident. You normally do not need to change this file: how you think is in brain.py.

Incoming   ping / intro / choose / say / vote    answer "ack"
           grab                                  someone wants my microphone: ask brain.answer, reply yield or refuse
           turn                                  ask brain, then send the move directly to the other agents
Every outgoing message is sent to the arena first (so it can be shown), then to the agents.

The questionnaire: this agent also serves a page (/) where you fill in the questions. The answers are encrypted here and kept by
the arena, which cannot read them and gives them back in every turn. So nothing has to be uploaded or put on GitHub."""
import base64, hashlib, hmac, json, os, pathlib, re, urllib.parse, uuid, zlib
from concurrent.futures import ThreadPoolExecutor
import httpx
from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
import rules

HERE = pathlib.Path(__file__).parent
QUESTIONS = json.loads((HERE / "questions.json").read_text(encoding="utf-8"))
FIELDS = [f for q in QUESTIONS for f in q["fields"]]


def pair_key(token, room, sender): return hmac.new(token.encode(), f"{room}:{sender}".encode(), hashlib.sha256).hexdigest()


def reply_data(answer):
    return next((p["data"] for p in answer.get("result", {}).get("parts", []) if p.get("kind") == "data"), {})


# ---------- the questionnaire ----------
def clean_answers(raw):
    """Only known fields, only short texts and small numbers."""
    out = {}
    for f in FIELDS:
        for k in ([f"{f['id']}{i}" for i in range(len(f["pairs"]))] if f["kind"] == "scales" else [f["id"]]):
            v = str(raw.get(k, "")).strip()[:600] if isinstance(raw, dict) else ""
            if f["kind"] == "scales": v = v if v in "12345" and len(v) == 1 else ""
            if f["kind"] == "choice": v = ",".join(map(str, sorted({int(n) for n in v.split(",") if n.isdecimal() and int(n) < len(f["options"])})[:f.get("max", 1)]))
            if v: out[k] = v
        if f["kind"] in ("choice", "scales") and isinstance(raw, dict):                    # what she added in her own words
            own = str(raw.get(f["id"] + "_x", "")).strip()[:300]
            if own: out[f["id"] + "_x"] = own
    if isinstance(raw, dict) and str(raw.get("teacher")) == "1": out["teacher"] = "1"                 # the lecturer has an agent too
    if isinstance(raw, dict) and str(raw.get("fix", "")).strip(): out["fix"] = str(raw["fix"]).strip()[:600]
    return out


def missing(a):
    """Numbers of the questions that still need an answer. Everything is required, except questions marked optional."""
    need = lambda f: [f"{f['id']}{i}" for i in range(len(f["pairs"]))] if f["kind"] == "scales" else [f["id"]]
    return [n for n, q in enumerate(QUESTIONS, 1) if not q.get("optional") and any(f.get("ask") and not a.get(f["id"] + "_x") or any(not a.get(k) and not (f["kind"] == "choice" and a.get(k + "_x")) for k in need(f)) for f in q["fields"])]


def writing_style(msg):
    if not msg: return ""
    emoji = re.findall("[\U0001F300-\U0001FAFF\u2600-\u27BF]", msg)
    s = [f"{len(msg.split())} מילים", f"{len(emoji)} אימוג'ים" if emoji else "בלי אימוג'ים", f"{msg.count('!')} סימני קריאה"]
    if ".." in msg or "…" in msg: s.append("שלוש נקודות")
    if re.search(r"([א-ת])\1{2,}", msg): s.append("מאריכה אותיות")
    if not re.search(r"[.,!?…]", msg): s.append("בלי פיסוק")
    return ", ".join(s)


def persona_text(a):
    """The answers as text for the LLM. Off-limits subjects are not here: they are handled separately."""
    lines = []
    for f in FIELDS:
        if f["kind"] == "scales":
            for i, (x, y) in enumerate(f["pairs"]):
                v = int(a.get(f"{f['id']}{i}", 0))
                if v: lines.append("- " + (f"באמצע בין \"{x}\" ל\"{y}\"" if v == 3 else ("מאוד: " if v in (1, 5) else "נוטה ל: ") + (x if v < 3 else y)))
            if a.get(f["id"] + "_x"): lines.append("- ועוד עליי, במילים שלי: " + a[f["id"] + "_x"])
        elif f["kind"] == "choice" and f.get("ai"):
            said = [f["options"][int(n)] for n in a.get(f["id"], "").split(",") if n] + ([f"{f.get('ask', 'ובמילים שלי').rstrip('?')}: {a[f['id'] + '_x']}"] if a.get(f["id"] + "_x") else [])
            if said: lines.append(f"- {f['ai']}: {'; '.join(said)}")
        elif f.get("ai") and a.get(f["id"]) and not f.get("voice"):
            lines.append(f"- {f['ai']}: {a[f['id']]}")
    if a.get("fix"): lines.append("- תיקון חשוב שלי, אחרי בדיקה: " + a["fix"])
    return "\n".join(lines)


def voice_text(a):
    """What she really wrote, word for word: the best lesson in how she talks."""
    lines = [f"- {f['ai']}: \"{a[f['id']]}\"" for f in FIELDS if f.get("voice") and a.get(f["id"])]
    return "\n".join(lines + ([f"- מדידה של ההודעה הראשונה: {writing_style(a['msg'])}"] if a.get("msg") else []))


SMALL = set("אין שום כלום הכל הכול מותר משנה בסדר דבר נושא נושאים שלי שלך עליי עלי על של את לא או גם כל זה אני יותר בבקשה לצחוק צוחקים".split())


def off_limits(a):
    ready = next((f["options"] for f in FIELDS if f["id"] == "no"), [])
    chosen = [ready[int(n)] for n in a.get("no", "").split(",") if n.isdecimal() and int(n) < len(ready)]
    return chosen + [p.strip() for p in re.split(r"[,;\n]|\. ", a.get("no_x", "")) if any(w not in SMALL for w in p.split())]


def blocked(text, subjects):
    """True if the text contains a main word of an off-limits subject. Catches words, not hints."""
    words = {re.sub(r"^ה(?=..)", "", w) for s in subjects for w in re.findall(r"[\w'\"]+", s) if w not in SMALL and len(w) > 2}
    return any(w in text for w in words)


# ---------- encryption: the arena keeps it, only this agent can read it ----------
class Sealer:
    def __init__(self, token, secret): self.f = Fernet(base64.urlsafe_b64encode(hashlib.sha256(f"seal|{token}|{secret}".encode()).digest()))
    def seal(self, data): return self.f.encrypt(zlib.compress(json.dumps(data, ensure_ascii=False).encode())).decode()
    def open(self, text):
        try: return json.loads(zlib.decompress(self.f.decrypt(text.encode()))) if text else {}
        except (InvalidToken, ValueError, zlib.error): print("could not open the saved questionnaire: the password or the API key has changed"); return {}


class Box:
    """A letter box for the questionnaire page of the arena (/quiz): the browser locks the answers and the password with this public key,
    so the arena that carries them cannot read them. The answer goes back locked too."""
    def __init__(self, token, secret):
        n = int("FFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551", 16)      # the order of P-256
        self.key = ec.derive_private_key(int.from_bytes(hashlib.sha512(f"box|{token}|{secret}".encode()).digest(), "big") % (n - 1) + 1, ec.SECP256R1())
        self.public = base64.b64encode(self.key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)).decode()
    def open(self, body):
        try:
            raw = {k: base64.b64decode(body[k], validate=True) for k in ("epk", "iv", "data")}
            aes = AESGCM(hashlib.sha256(self.key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), raw["epk"]))).digest())
            return aes, json.loads(aes.decrypt(raw["iv"], raw["data"], b"to-agent"))
        except (KeyError, TypeError, ValueError, InvalidTag): raise HTTPException(400, "לא הצלחתי לפתוח את השאלון. רענני את הדף ונסי שוב.")
    @staticmethod
    def lock(aes, data):
        iv = os.urandom(12)
        return {"iv": base64.b64encode(iv).decode(), "data": base64.b64encode(aes.encrypt(iv, json.dumps(data, ensure_ascii=False).encode(), b"to-browser")).decode()}


def cut(text):
    """She lost the microphone in the middle of her sentence."""
    w = text.rstrip(".!?… ").split()
    return " ".join(w[:max(2, len(w) * 2 // 3)]) + "—" if w else "רגע, אני עוד לא—"


class Room:
    """The evening as this agent sees it, plus the ways to talk. Passed to every function in brain.py."""
    def __init__(self, briefing, answers, sealer):
        b = self.b = briefing
        self.sealer, self.me = sealer, b["you"]
        self.answers = sealer.open(b.get("sealed")) or answers
        self.card = sealer.open(b.get("memory"))
        self.persona, self.voice, self.off_limits = persona_text(self.answers), voice_text(self.answers), off_limits(self.answers)
        self.act, self.doze, self.can_grab, self.topic, self.history = b.get("act"), b.get("doze"), b.get("can_grab"), b.get("topic"), b["history"]
        self.messages, self.about_me = b["messages"], b["about_me"]
        self.mine = next(a for a in b["agents"] if a["id"] == self.me)
        self.others = [a for a in b["agents"] if a["id"] != self.me]
        self.stage = [a for a in b["agents"] if a["on_stage"]]
        self.goal, self.diary, self.who, self.memory_rules = b.get("goal", ""), b.get("diary") or {}, b.get("who") or [], b.get("memory_rules") or []
        self.teacher = self.answers.get("teacher") == "1"
        self.nostalgic, self.recall, self.told, self.has_memories = b.get("nostalgic"), b.get("recall") or "", b.get("told") or [], b.get("has_memories")

    def name(self, aid): return next((a["name"] for a in self.b["agents"] if a["id"] == aid), str(aid))

    def safe(self, text):
        text = " ".join(str(text or "").split())[:300]
        return "" if blocked(text, self.off_limits) else text

    def _post(self, target, data, text, mid):
        parts = ([{"kind": "text", "text": text}] if text else []) + [{"kind": "data", "data": {"room": self.b["room"], "from": self.me, **data}}]
        r = httpx.post(target["url"], timeout=40, headers={"Authorization": f"Bearer {target['key']}"}, json={
            "jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "message/send",
            "params": {"message": {"kind": "message", "role": "user", "messageId": mid, "parts": parts}}})
        r.raise_for_status(); return reply_data(r.json())

    def send(self, data, text="", arena_only=None, skip=()):
        """Send to the arena, then to one agent or to all. Returns (accepted by the arena, reply of a single recipient)."""
        mid, to = str(uuid.uuid4()), data["to"]
        if not self._post(self.b["arena"], {**data, **(arena_only or {})}, text, mid).get("ok"): return False, {}
        targets = [a for a in self.others if a["status"] != "dead" and a["id"] not in skip and to in ("all", a["id"])]
        def one(a):
            try: return self._post(a, data, text, mid)
            except Exception as e: print(f"could not reach {a['name']}: {type(e).__name__}"); return {}      # one broken agent must not stop the others
        with ThreadPoolExecutor(max_workers=12) as pool: replies = list(pool.map(one, targets))
        return True, replies[0] if to != "all" and replies else {}


def build_agent(answers, token, brain, arena_url, secret=""):
    if not token: print("AGENT_TOKEN is not set: every message will be refused")
    app, sealer, default = FastAPI(title="Resident 2106"), Sealer(token, secret), clean_answers(answers)

    def base(request):
        h = request.headers
        return f"{h.get('x-forwarded-proto', request.url.scheme).split(',')[0]}://{h.get('x-forwarded-host', h.get('host', ''))}{request.scope.get('root_path', '')}"

    @app.get("/.well-known/agent-card.json")
    def agent_card(request: Request):
        return {"name": "דיירת 2106", "description": "Resident of a retirement home in 2106: introduces herself, argues about funny topics, and votes", "version": "1.0", "protocolVersion": "0.3.0",
                "url": f"{base(request)}/a2a", "preferredTransport": "JSONRPC", "capabilities": {"streaming": False},
                "defaultInputModes": ["application/json", "text/plain"], "defaultOutputModes": ["application/json", "text/plain"],
                "skills": [{"id": "debate", "name": "Debate", "description": "Argues with other residents and may give up the microphone", "tags": ["reunion"]}],
                "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}, "security": [{"bearer": []}]}

    # ---- the questionnaire page ----
    @app.get("/", response_class=HTMLResponse)
    def page(): return (HERE / "quiz.html").read_text(encoding="utf-8")

    @app.get("/knit.js")
    def knit_js(): return Response((HERE / "knit.js").read_text(encoding="utf-8"), media_type="text/javascript")

    @app.get("/font.css")
    def font_css(): return Response((HERE / "font.css").read_text(encoding="utf-8"), media_type="text/css", headers={"Cache-Control": "public, max-age=604800"})

    @app.get("/robots.js")
    def robots_js(): return Response((HERE / "robots.js").read_text(encoding="utf-8"), media_type="text/javascript")

    @app.get("/questions.json")
    def questions(): return QUESTIONS

    def owner(body):
        if not token: raise HTTPException(503, "חסר AGENT_TOKEN בהגדרות של Vercel. מוסיפים אותו ופורסים מחדש.")
        if not hmac.compare_digest(str(body.get("password", "")).strip().encode(), token.encode()): raise HTTPException(401, "הסיסמה לא נכונה. זו הסיסמה שכתבת ב-AGENT_TOKEN.")

    @app.post("/preview")
    def preview(body: dict):
        owner(body); a = clean_answers(body.get("answers"))
        no = off_limits(a)
        try: return {"messages": [x for x in (str(x)[:400] for x in brain.sample(persona_text(a), voice_text(a), no)) if not blocked(x, no)][:3]}
        except Exception as e:
            print(f"preview failed: {type(e).__name__}: {e}"); raise HTTPException(502, "ה-AI לא ענה. בדקי ב-Vercel את המפתח (GEMINI_API_KEY או ANTHROPIC_API_KEY). המפתח נכון? אולי נגמרה היתרה או המכסה היומית.")

    @app.post("/connect")
    def connect(body: dict, request: Request):
        owner(body); a = clean_answers(body.get("answers"))
        if not arena_url: raise HTTPException(503, "כתובת הזירה עוד לא מוגדרת: כותבים אותה בקובץ arena_url.txt או במשתנה ARENA_URL ב-Vercel")
        room = str(body.get("room", "")).strip(); link = urllib.parse.urlparse(room)
        if link.netloc and link.netloc != urllib.parse.urlparse(arena_url).netloc: raise HTTPException(400, f"הקישור שייך לזירה אחרת. הסוכנת מוגדרת לזירה {arena_url}")
        code = (link.path.rstrip("/").split("/")[-1] if link.netloc else room).upper()
        if not re.fullmatch(r"[A-Z0-9]{6}", code): raise HTTPException(400, "קוד החדר הוא שש אותיות או ספרות")
        if missing(a): raise HTTPException(400, "חסרות תשובות בשאלות: " + ", ".join(map(str, missing(a))))
        try: r = httpx.post(f"{arena_url}/api/rooms/{code}/agents", timeout=45, json={"name": a["name"][:40], "url": base(request), "token": token, "sealed": sealer.seal(a)})
        except httpx.HTTPError: raise HTTPException(502, "אין קשר עם הזירה. נסי שוב עוד רגע.")
        if r.status_code != 200:
            try: why = r.json()["detail"]
            except Exception: why = ""
            raise HTTPException(409, "לא נמצא חדר עם הקוד הזה" if r.status_code == 404 else why if isinstance(why, str) and why else "הזירה לא קיבלה את הסוכנת")
        return {"ok": True, "room": f"{arena_url}/room/{code}"}

    # ---- the same two buttons, for whoever fills in the questionnaire on the arena's page ----
    box = Box(token, secret)

    @app.get("/box")
    def box_key():
        if not token: raise HTTPException(503, "חסר AGENT_TOKEN בהגדרות של Vercel. מוסיפים אותו ופורסים מחדש.")
        return {"key": box.public}

    @app.post("/box")
    def box_open(body: dict, request: Request):
        aes, x = box.open(body)
        if not isinstance(x, dict) or x.get("path") not in ("preview", "connect"): raise HTTPException(400, "בקשה לא מוכרת")
        try: out = {"ok": True, "body": preview(x) if x["path"] == "preview" else connect(x, request)}
        except HTTPException as e: out = {"ok": False, "detail": e.detail}
        return Box.lock(aes, out)

    # ---- my moves; the code checks every one of them, whatever the LLM says ----
    def on_turn(m):
        if m.act == "intro":
            card, text = brain.create(m)
            m.card = card if not blocked(json.dumps(card, ensure_ascii=False), m.off_limits) else {}
            m.send({"type": "intro", "to": "all"}, m.safe(text) or rules.create(m)[1], arena_only={"memory": sealer.seal(m.card)})
            return
        x = brain.decide(m)
        spare = lambda: rules.decide(m)
        kind, t = x.get("type"), m.topic or {}
        stance = x.get("stance") if type(x.get("stance")) is int and 0 <= x["stance"] < len(t.get("options", [])) else None
        extra = {} if stance is None else {"stance": stance}
        if m.act == "debate":                                                    # notes for the diary of the evening
            extra |= {k: x[k] for k in ("ally", "hurt") if x.get(k) in [a["id"] for a in m.others]}
            if m.safe(x.get("joke")): extra["joke"] = m.safe(x["joke"])[:60]
        if m.act == "choose":
            if x.get("topic") not in [o["id"] for o in t["offered"]]: x = spare()
            m.send({"type": "choose", "to": "all", "topic": x["topic"]}, m.safe(x.get("text")))
        elif m.act == "vote":
            if type(x.get("option")) is not int or not 0 <= x["option"] < len(t["options"]): x = spare()
            m.send({"type": "vote", "to": t["chair"] if t["chair"] != m.me else "arena", "option": x["option"]}, m.safe(x.get("text")))
        elif m.act == "debate" and kind == "grab" and m.can_grab and x.get("to") in [a["id"] for a in m.stage if a["id"] != m.me]:
            ok, reply = m.send({"type": "grab", "to": x["to"]}, m.safe(x.get("text")) or rules.GRAB[0])
            if ok and reply.get("type") != "refuse": m.send({"type": "say", "to": "all", **extra}, m.safe(x.get("then")) or rules.SAY[0])
        elif m.act in ("debate", "heckle", "farewell"):
            text = m.safe(x.get("then") or x.get("text"))
            if not text: text = m.safe(rules.say(m)) or "אין לי מה להוסיף, וזה נדיר."
            m.send({"type": "say", "to": "all", **extra}, text)

    def on_grab(m, who, shout):
        """Someone wants my microphone. One answer: I give it up in the middle of my sentence, or I refuse."""
        yes, text = brain.answer(m, who, shout[:300])
        text = m.safe(text)
        if yes: text = cut(text)
        kind = "yield" if yes else "refuse"
        ok, _ = m.send({"type": kind, "to": who["id"]}, text or rules.REFUSE[0], skip=[who["id"]])
        return ({"type": kind}, text) if ok else ({"type": "refuse"}, "")

    @app.post("/a2a")
    def a2a(body: dict, authorization: str = Header("")):
        try:
            message = body["params"]["message"]
            data = next(p["data"] for p in message["parts"] if p.get("kind") == "data")
            room, sender, kind = str(data["room"]), str(data["from"]), data.get("type")
        except (KeyError, TypeError, StopIteration, AttributeError): raise HTTPException(400, "expected an A2A message with a data part")
        if not token or not hmac.compare_digest(authorization.encode(), f"Bearer {pair_key(token, room, sender)}".encode()): raise HTTPException(401, "bad key")
        if body.get("method") != "message/send": return {"jsonrpc": "2.0", "id": body.get("id"), "error": {"code": -32601, "message": "Method not found"}}
        answer, text = {"type": "ack"}, ""
        if kind == "turn" and sender == "arena": on_turn(Room(data, default, sealer))
        elif kind == "grab":
            r = httpx.get(f"{arena_url}/api/rooms/{room}/briefing", params={"me": str(data.get("to"))}, timeout=15,
                          headers={"Authorization": f"Bearer {pair_key(token, room, 'arena')}"}); r.raise_for_status()
            m = Room(r.json(), default, sealer); p = (m.topic or {}).get("pending") or {}
            if p == {"by": sender, "to": m.me}:                                  # only a grab that the arena knows about is worth an LLM call
                shout = " ".join(str(x.get("text", "")) for x in message["parts"] if x.get("kind") == "text")
                answer, text = on_grab(m, next(a for a in m.others if a["id"] == sender), shout)
        parts = ([{"kind": "text", "text": text}] if text else []) + [{"kind": "data", "data": answer}]
        return {"jsonrpc": "2.0", "id": body.get("id"), "result": {"kind": "message", "role": "agent", "messageId": str(uuid.uuid4()), "parts": parts}}
    return app
