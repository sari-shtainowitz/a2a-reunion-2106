"""Packs the questionnaire into one file that works without internet: python tools/make_offline.py"""
import json, pathlib
A = pathlib.Path(__file__).parent.parent / "student-agent"
OUT = A.parent / "offline" / "quiz-2106.html"

def make():
    t = lambda f: (A / f).read_text(encoding="utf-8")
    questions = json.dumps(json.loads(t("questions.json")), ensure_ascii=False).replace("<", "\\u003c")
    s = t("quiz.html")
    for old, new in (('<link href="/font.css" rel="stylesheet">', "<style>" + t("font.css") + "</style>"),
                     ('<script src="knit.js"></script><script src="robots.js"></script>', f'<script>{t("knit.js")}</script><script>{t("robots.js")}</script><script>window.QUIZ_OFFLINE={questions}</script>')):
        assert s.count(old) == 1; s = s.replace(old, new)
    return s

if __name__ == "__main__": OUT.write_text(make(), encoding="utf-8")
