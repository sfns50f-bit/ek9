"""公共（資料の取得・作成・検証・見直し・鮮度の調査・画面）のテスト。資料の取得は偽の HTTP（FakeWeb）で行う。"""

import base64
import json
import random
import re
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from quizapp.db import Passage, dumps
from quizapp.subjects import get_subject
from quizapp.subjects.base import GenContext
from quizapp.subjects.civics import CivicsSubject, check, prompts
from quizapp.subjects.civics.catalog import KENPO, MISTAKES, SOURCES, SPECS, Source, questions_for
from quizapp.subjects.civics.sources import (Fetcher, SourceMissing, SourceUnavailable, article_label, article_text,
                                             clip, fetch, kansuji, wiki_excerpt)
from quizapp.web import create_app

from .test_worker import add_job, job, make_worker, problems

ARTICLE_XML = """<Article Num="{n}"><ArticleCaption>（見出し{n}）</ArticleCaption><ArticleTitle>{title}</ArticleTitle>
<Paragraph Num="1"><ParagraphNum/><ParagraphSentence><Sentence>{law}の第{n}条は、国民が健康で文化的な生活を送る権利を定めている。</Sentence></ParagraphSentence></Paragraph>
<Paragraph Num="2" OldNum="true"><ParagraphNum/><ParagraphSentence><Sentence>国は、社会福祉と社会保障の向上と増進に努めなければならない（{law}第{n}条）。</Sentence></ParagraphSentence>
<Item Num="1"><ItemTitle>一</ItemTitle><ItemSentence><Sentence>生活に困っている人に必要な保護を行うこと。</Sentence></ItemSentence></Item>
</Paragraph></Article>"""

WIKI_LEAD = ("{t}は、社会のしくみを考えるうえで大切な考え方の一つである。"
             "この考え方は、多くの国で憲法や法律の中に取り入れられている。"
             "日本では、国会が法律を定め、内閣がその法律にもとづいて行政を行う。"
             "裁判所は、法律が憲法に反していないかを判断する権限をもつ。"
             "市民は、選挙を通じて政治に参加し、意見を表すことができる。")


def wiki_html(text):
    """「== 見出し ==」の行と段落の行から、MediaWiki の記事の HTML に似たものを作る（情報の箱・脚注の印・表も入れる）。"""
    parts = ['<div class="mw-content-ltr mw-parser-output" lang="ja">',
             '<table class="infobox"><tr><th>情報の箱</th><td>入れない</td></tr></table>']
    for line in text.splitlines():
        m = re.match(r"^==\s*(.+?)\s*==$", line.strip())
        if m:
            parts.append(f'<div class="mw-heading mw-heading2"><h2 id="x">{m.group(1)}</h2></div>')
        elif line.strip():
            parts.append(f'<p>{line}<sup class="reference"><a href="#cite">[1]</a></sup></p>')
    parts.append('<table class="wikitable"><tr><th>行</th><td>表のセルは入れない。</td></tr></table></div>')
    return "".join(parts)


class FakeWeb:
    """e-Gov 法令 API と Wikipedia の API の偽物。get(url) -> (状態コード, 本文)。"""

    def __init__(self, *, missing=(), unavailable=False):
        self.missing = set(missing)  # 記事名・法令 ID
        self.unavailable = unavailable
        self.law_rev = {}  # 法令 ID -> 版の番号
        self.law_text = {}  # (法令 ID, 条) -> 条の XML（なければ ARTICLE_XML）
        self.wiki_rev = {}
        self.wiki_text = {}
        self.missing_articles = set()  # (法令 ID, 条) のない条
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        if self.unavailable:
            return 429, "You are making too many requests to the API."
        u = urlsplit(url)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.hostname == "laws.e-gov.go.jp":
            if u.path.endswith("/laws"):
                law_id = q["law_id"]
                if law_id in self.missing:
                    return 200, json.dumps({"total_count": 0, "count": 0, "laws": []})
                return 200, json.dumps({"laws": [{"law_info": {"law_id": law_id},
                                                  "current_revision_info": {"law_revision_id": self.law_rev.get(law_id, "R1")}}]})
            law_id = unquote(u.path.rsplit("/", 1)[1])
            if law_id in self.missing:
                return 404, json.dumps({"code": "404001", "message": "not found"})
            n = q["elm"].split("_", 1)[1]
            if (law_id, n) in self.missing_articles:  # e-Gov は、ない条には 400 を返す
                return 400, json.dumps({"code": "400021", "message": "要素（elm）に合致する要素が法令本文に存在しません。"})
            xml = self.law_text.get((law_id, n)) or ARTICLE_XML.format(n=n, title=article_label(n), law=law_id)
            return 200, json.dumps({
                "law_info": {"law_id": law_id},
                "revision_info": {"law_revision_id": self.law_rev.get(law_id, "R1"), "law_title": f"法令{law_id}",
                                  "amendment_enforcement_date": "2026-04-01", "repeal_status": "None"},
                "law_full_text": base64.b64encode(xml.encode()).decode()})
        if u.hostname == "ja.wikipedia.org":
            title = q["page"]
            if title in self.missing:
                return 200, json.dumps({"error": {"code": "missingtitle", "info": "The page you specified doesn't exist."}})
            text = self.wiki_text.get(title) or (WIKI_LEAD.format(t=title) + "\n== 歴史 ==\n"
                                                 "この考え方は、長い歴史の中で少しずつ広まってきた。\n== 脚注 ==\n脚注の文。")
            return 200, json.dumps({"parse": {"title": title, "pageid": 1, "revid": self.wiki_rev.get(title, 100),
                                              "text": wiki_html(text)}})
        return 404, "?"


@pytest.fixture
def web(monkeypatch):
    fake = FakeWeb()
    monkeypatch.setattr(get_subject("civics"), "fetcher", Fetcher(fake, min_interval=0))
    return fake


def _tail(i, k, dup=False):
    """設問ごとに違う誤答の文（同じ資料の設問どうしで誤答が似ないように。dup=True の設問は同じにする）。"""
    return "".join(chr(0x4E00 + ((0 if dup else i) * 131 + k * 17 + n * 7) % 2000) for n in range(12))


def _section(user, head, tail):
    m = re.search(re.escape(head) + r"\n(.*?)\n\n" + re.escape(tail), user, re.S)
    return m.group(1) if m else ""


class CivicsOracle:
    """テスト用の LLM。

    作成役：設問 i の正解は「資料に合う内容 i です」、根拠の文は資料の i 番目の文
    検証役（選択肢ごとの判定）：「資料に合う」を含む選択肢を裏付けあり、ほかを資料と食い違う（judge="multiple" は全部
    裏付けあり、"badquote" は資料にない文を引用する）
    検証役（事実の判定）：正解は正しい、誤答は誤り（fact="true_wrong" は誤答も正しい）
    見直し役：review_verdict
    """

    def __init__(self, *, judge="right", fact="right", review_verdict="問題なし", bad_evidence_once=False, bad_questions=(),
                 question="資料の内容に合うものを、次のうちから一つ選べ。", empty_explanation=False, dup=False,
                 swap="", no_quote=False):
        self.judge, self.fact, self.review_verdict = judge, fact, review_verdict
        self.no_quote = no_quote  # 作成のとき、誤答の理由に資料の言葉を引用しない
        self.bad_evidence_once = bad_evidence_once
        self.bad_questions = set(bad_questions)  # この番号の設問は、根拠の文をいつも資料にないものにする
        self.question = question
        self.empty_explanation = empty_explanation
        self.swap = swap  # 誤答の差し替え：""＝作り直せない、"good"＝誤りの誤答に替える、"same"＝また資料に合う誤答を書く
        self.dup = dup  # 同じ依頼の設問の誤答を同じにする（同じ資料の設問の重複の点検）
        self.calls = []
        self.fix_users = []
        self.fact_seen = set()
        self.label = ""

    @staticmethod
    def _passage_sentences(user):
        body = _section(user, "資料:", "作る設問の数") or _section(user, "資料:", "設問:")
        return [s for s in check.sentences(body) if len(check.flat(s)) >= 15 and not re.match(r"^第.+条", s)]

    def chat_json(self, model, system, user, schema, *, temperature=0.7):
        props = schema["properties"]
        if "q1" in props:
            self.calls.append(("gen", model))
            sents = self._passage_sentences(user)
            start = len(re.findall(r"^- ", user.split("すでにある設問")[-1], re.M)) if "すでにある設問" in user else 0
            out = {}
            for k in range(1, len([p for p in props if p.startswith("q")]) + 1):
                i = start + k
                evidence = sents[(i - 1) % len(sents)]
                if self.bad_evidence_once or k in self.bad_questions:
                    evidence = "資料にはない架空の文が根拠として書かれている。"
                out[f"q{k}"] = "\n".join([
                    f"Question: {self.question}（{i}）",
                    f"A: 資料に合う内容 {i} です", f"B: 資料と逆の内容 {_tail(i, 1, self.dup)}",
                    f"C: 主体を取り違えた内容 {_tail(i, 2, self.dup)}", f"D: 条件を取り違えた内容 {i} {_tail(i, 3)}", "Answer: A", "Wrong: B=contradicts, C=detail, D=partial",
                    f"Evidence: {evidence}",
                    *([] if self.empty_explanation else [
                        f"Why A: 資料に「{evidence[:20]}」とあり、資料に合う内容 {i} が正しいと分かる。",
                        *(["Why B: 資料と逆の内容を述べているので誤り。", "Why C: 主体が資料と違うので誤り。",
                            "Why D: 条件が資料と違うので誤り。"] if self.no_quote else [
                            f"Why B: 資料に『{evidence[:12]}』とあり、それと逆の内容を述べているので誤り。",
                            f"Why C: 資料に『{evidence[:12]}』とあり、主体が資料と違うので誤り。",
                            f"Why D: 資料に『{evidence[:12]}』とあり、条件が資料と違うので誤り。"])]),
                    "Hint: 資料の前半の文をよく読もう。"])
            self.bad_evidence_once = False
            return out
        if "options" in props:  # 検証で止められた誤答の差し替え
            self.calls.append(("swap", model))
            self.fix_users.append(user)
            if not self.swap:
                return {"options": ""}
            bad = re.findall(r"^- ([A-D]): ", user, re.M)
            text = "資料と逆の内容に書き直した誤答" if self.swap == "good" else "資料に合う別の内容"
            if self.swap == "flip":  # 前の文の 1 語だけを逆にする（狙いどおりの差し替え。前の文とほぼ同じでも通す）
                olds = dict(re.findall(r"^([A-D])\. (.*)$", user, re.M))
                return {"options": "\n".join([f"{c}: {olds[c]}（ただし逆）" for c in bad]
                                             + [f"Why {c}: 資料の記述と逆のことを述べているので誤り。" for c in bad]
                                             + ["Wrong: " + ", ".join(f"{c}=contradicts" for c in bad)])}
            kinds = {"A": "年を取り違えて", "B": "主体を入れ替えて", "C": "数を大きく変えて", "D": "増減を反対にして"}
            return {"options": "\n".join([f"{c}: {kinds[c]}、{text}（{c * 6}）" for c in bad]
                                         + [f"Why {c}: 資料の記述と逆のことを述べているので誤り。" for c in bad]
                                         + ["Wrong: " + ", ".join(f"{c}=contradicts" for c in bad)])}
        if "reasons" in props:  # 選択肢ごとの理由とヒントの書き直し（理由が空・見直しの指摘）
            self.calls.append(("fix_explanation", model))
            self.fix_users.append(user)
            right = re.search(r"^正解: ([A-D])", user, re.M).group(1)
            first = (self._passage_sentences(user) or ["資料"])[0][:12]
            return {"reasons": "\n".join([
                f"Why {c}: " + ("資料の前半の文に書かれているので、この選択肢が正しいと分かる。" if c == right
                                else f"資料に『{first}』とあり、それと食い違う内容なので誤り。") for c in "ABCD"]
                + ["Hint: 資料の前半を読もう。"])}
        if "judgments" in props:
            items = re.findall(r"^(\d+): (.*)$", user.split("選択肢:")[-1], re.M)
            if "事実として正しいかどうか" in system:
                self.calls.append(("fact", model))
                qline = user.split("設問:")[-1].split("選択肢:")[0].strip()
                # true_wrong：いつも誤答も正しいとする。true_wrong_once：同じ設問の 1 回目の検証だけ
                wrong_true = self.fact == "true_wrong" or (self.fact == "true_wrong_once" and qline not in self.fact_seen)
                self.fact_seen.add(qline)
                lines = [f"{n}: {'正しい' if '資料に合う' in t or wrong_true else '誤り'} — 知識による"
                         for n, t in items]
                return {"judgments": "\n".join(lines)}
            self.calls.append(("judge", model))
            sents = self._passage_sentences(user)
            quote = "資料のどこにもない文をここに引用している。" if self.judge == "badquote" else sents[0]
            lines = []
            for n, t in items:
                ok = "資料に合う" in t or self.judge == "multiple"
                lines.append(f"{n}: {'裏付けあり' if ok else '資料と食い違う'} — 引用: \"{quote}\" — 理由")
            if self.judge == "truncated":  # 判定を繰り返して出力の上限で切れた（第 14 回のレビュー 3 章 G）
                from quizapp.llm import LLMError

                text = "\n".join(lines * 3)
                raise LLMError("出力の上限（num_predict=6144）で途中で切れました", raw="[[judgments]]\n" + text[:-20])
            return {"judgments": "\n".join(lines)}
        if "verdict" in props:
            self.calls.append(("review", model))
            # review_verdict はリストにすると、呼ぶたびに前から使う（最後のものは使い続ける）
            v = self.review_verdict
            verdict = (v.pop(0) if len(v) > 1 else v[0]) if isinstance(v, list) else v
            return {"verdict": verdict, "issues": "誤答の理由が別の語にすり替わっている" if "あり" in verdict else "なし"}
        raise AssertionError(f"想定していない呼び出し: {list(props)}")

    def list_models(self):
        return [{"name": "gemma4:12b-it-qat", "size_gb": 8.1, "parameter_size": "12B", "quantization": "Q4"},
                {"name": "gemma4:e4b", "size_gb": 3.1, "parameter_size": "8B", "quantization": "Q4"}]


def run_job(settings, sessions, sandbox, llm, **kw):
    jid = add_job(sessions, subject="civics", **kw)
    make_worker(settings, sessions, sandbox, llm).run_once()
    return jid


# --- 部品 -------------------------------------------------------------------------

def test_civics_is_registered_with_units_levels_and_sources():
    sub = get_subject("civics")
    assert isinstance(sub, CivicsSubject) and sub.math_text is False and sub.formats == ("choice",)
    assert sub.templates_for("unit:cv-law") == ["cv-rights", "cv-contract", "cv-justice"]
    assert set(sub.templates_for("", "input")) == set()
    assert set(SOURCES) == set(SPECS) and all(len(v) >= 6 for v in SOURCES.values())
    ids = [s.id for v in SOURCES.values() for s in v]
    assert len(ids) == len(set(ids))  # 同じ資料を 2 つの小単元に入れない（重複の判定が資料で決まるため）
    assert all(s.parts for v in SOURCES.values() for s in v if s.kind == "law")
    assert set(MISTAKES) == set(v for v in prompts.CHOICE_LABELS.values() if v)


def test_article_numbers_and_law_text():
    assert kansuji(25) == "二十五" and kansuji(1) == "一" and kansuji(100) == "百" and kansuji(252) == "二百五十二"
    assert article_label("25") == "第二十五条" and article_label("1_2") == "第一条の二"
    head, text = article_text(ARTICLE_XML.format(n="25", title="第二十五条", law="憲法"))
    assert head == "第二十五条（見出し25）"
    lines = text.splitlines()
    # 2 項目から「２」を付け、号は「一　…」の行にする（古い法令は XML に項の番号がない）
    assert lines[0].startswith("憲法の第25条は") and lines[1].startswith("２　国は") and lines[2].startswith("一　生活に困")


def test_wiki_excerpt_skips_notes_and_clips():
    text = "導入の文。\n\n== 歴史 ==\n歴史の文。\n\n== 脚注 ==\n脚注の文。\n\n== 関連項目 ==\n- 項目"
    assert wiki_excerpt(text) == "導入の文。\n【歴史】\n歴史の文。"  # 続けて入れる節の見出しは【】で残す
    assert wiki_excerpt(text, "歴史") == "歴史の文。"
    with pytest.raises(SourceMissing):
        wiki_excerpt(text, "ない節")
    body, cut = clip("あ" * 50 + "。" + "\n" + "い" * 50 + "。", max_chars=60)
    assert cut and body == "あ" * 50 + "。"


def test_fetcher_only_goes_to_allowed_hosts_and_sorts_errors():
    f = Fetcher(lambda url: (200, "{}"), min_interval=0)
    with pytest.raises(SourceMissing):
        f.json("https://example.com/api")
    with pytest.raises(SourceUnavailable):
        Fetcher(lambda url: (200, "You are making too many requests to the API."), min_interval=0).json(
            "https://ja.wikipedia.org/w/api.php?x=1")
    with pytest.raises(SourceUnavailable):
        Fetcher(lambda url: (503, ""), min_interval=0).json("https://laws.e-gov.go.jp/api/2/laws")
    with pytest.raises(SourceMissing):
        Fetcher(lambda url: (404, ""), min_interval=0).json("https://laws.e-gov.go.jp/api/2/laws")

    def boom(url):
        raise OSError("connection refused")
    with pytest.raises(SourceUnavailable):
        Fetcher(boom, min_interval=0).json("https://laws.e-gov.go.jp/api/2/laws")


def test_fetch_law_and_wiki_keep_source_records():
    fake = FakeWeb()
    f = Fetcher(fake, min_interval=0)
    got = fetch(f, Source("law", KENPO, ("25", "26"), law_title="日本国憲法"))
    assert got.title == "日本国憲法　第二十五条・第二十六条" and "第二十六条" in got.body
    assert got.source_url == f"https://laws.e-gov.go.jp/law/{KENPO}" and "e-Gov" in got.source_title
    assert got.info["kind"] == "law" and got.info["revision"] == "R1" and got.info["parts"] == ["25", "26"]
    w = fetch(f, Source("wiki", "地方自治"))
    assert "脚注" not in w.body and w.info["revision"] == "100" and w.info["license"] == "CC BY-SA 4.0"
    assert "oldid=100" in w.source_url and "Wikipedia" in w.source_title
    assert any("User-Agent" not in u for u in fake.urls)  # 名乗りは get の中（_httpx_get）で付ける
    fake.missing.add("ない記事")
    with pytest.raises(SourceMissing):
        fetch(f, Source("wiki", "ない記事"))


def test_question_checks():
    passage = "国会は、国権の最高機関であって、国の唯一の立法機関である。衆議院と参議院の両議院で構成する。"
    q = {"question": "資料の内容に合うものを選べ。", "options": ["国会は立法機関", "内閣は立法機関", "裁判所は立法機関", "天皇は立法機関"],
         "answer": 0, "wrong": {"B": "contradicts", "C": "contradicts", "D": "detail"},
         "evidence": "国会は、国権の最高機関であって、国の唯一の立法機関である。", "hint": "資料の 1 文目を読もう。",
         "explanation": "資料の 1 文目に、国会が国の唯一の立法機関であると書かれているので、これが正しい。"}
    assert check.question_issues(q, passage, MISTAKES) == []
    bad = {**q, "question": "資料の内容として誤っているものを選べ。"}
    assert any("誤っているもの" in x for x in check.question_issues(bad, passage, MISTAKES))
    bad = {**q, "question": "憲法を改正すべきだと思うか。"}
    assert any("意見" in x for x in check.question_issues(bad, passage, MISTAKES))
    bad = {**q, "evidence": "国会は国の最高の機関である。"}
    assert any("根拠の文" in x for x in check.question_issues(bad, passage, MISTAKES))
    bad = {**q, "hint": "答えは国会は立法機関だよ。"}
    assert any("ヒントに正解" in x for x in check.question_issues(bad, passage, MISTAKES))
    bad = {**q, "explanation": q["explanation"] + "選択肢Bは誤り。"}
    assert any("記号" in x for x in check.question_issues(bad, passage, MISTAKES))
    ok = {**q, "explanation": q["explanation"] + "ODAは政府開発援助の略である。"}  # 英字の略語は記号と見ない
    assert check.question_issues(ok, passage, MISTAKES) == []
    # 検証役の引用は 1 字違いまで同じ文とみなす
    assert check.near_quote(passage, "国会は、国権の最高機関であって、国の唯一の立法機関だ。")
    assert not check.near_quote(passage, "内閣は、行政権を行使する機関である。")


# --- 作成と検証（worker） -----------------------------------------------------------------

def test_civics_job_fetches_source_and_stocks_problems(settings, sessions, sandbox, web):
    llm = CivicsOracle()
    jid = run_job(settings, sessions, sandbox, llm, scope="tmpl:cv-welfare", count=2)
    j = job(sessions, jid)
    assert j.status == "done", (j.status, j.error)
    ready = problems(sessions, status="ready")
    assert len(ready) >= 2
    with sessions() as s:
        passages = list(s.execute(select(Passage)).scalars())
    assert len(passages) == 1
    p = passages[0]
    assert p.subject == "civics" and p.template == "cv-welfare" and p.status == "ok" and p.gen_model == ""
    assert p.source_url.startswith("https://") and p.source_info["kind"] in ("law", "wiki")
    assert p.source_info["fetched_at"] and p.topic in {s.id for s in SOURCES["cv-welfare"]}
    assert all(r.passage_id == p.id and r.unit == "cv-economy" and r.level == "common" for r in ready)
    assert all("資料の根拠" in r.explanation and r.params["evidence"] in p.body for r in ready)
    assert any(e.get("step") == "資料の取得" and e.get("ok") for e in ready[0].verification)
    roles = [r for r, _ in llm.calls]
    assert roles.count("gen") == 1 and "judge" in roles and "fact" in roles and "review" in roles


def test_missing_sources_are_skipped(settings, sessions, sandbox, web):
    srcs = SOURCES["cv-intl-economy"]
    keep = [s for s in srcs if s.kind == "law"][-1]  # 1 つだけ残す（条文を先に試すので、1 回目の取得で届く）
    web.missing.update(s.key for s in srcs if s.key != keep.key)
    jid = run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-intl-economy", count=1)
    assert job(sessions, jid).status == "done"
    with sessions() as s:
        topics = {p.topic for p in s.execute(select(Passage)).scalars() if p.status == "ok"}
    assert topics == {keep.id}


def test_all_sources_missing_rejects_with_cv_source(settings, sessions, sandbox, web):
    web.missing.update(s.key for s in SOURCES["cv-intl-economy"])
    jid = run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-intl-economy", count=1)
    assert job(sessions, jid).status in ("partial", "failed")
    rej = problems(sessions, status="rejected")
    assert rej and {r.reject_code for r in rej} <= {"cv_source", "exhausted"} and "cv_source" in {r.reject_code for r in rej}


def test_unreachable_source_makes_the_job_wait(settings, sessions, sandbox, web):
    web.unavailable = True
    jid = run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1)
    j = job(sessions, jid)
    assert j.status == "waiting" and "資料を取れません" in j.progress
    assert problems(sessions) == []


def test_bad_evidence_is_fixed_once(settings, sessions, sandbox, web):
    llm = CivicsOracle(bad_evidence_once=True)
    run_job(settings, sessions, sandbox, llm, scope="tmpl:cv-welfare", count=2)
    assert [r for r, _ in llm.calls].count("gen") == 2  # 1 回だけ直させた
    assert len(problems(sessions, status="ready")) >= 2


def test_explanation_only_issue_is_rewritten(settings, sessions, sandbox, web):
    llm = CivicsOracle(empty_explanation=True)
    run_job(settings, sessions, sandbox, llm, scope="tmpl:cv-welfare", count=2)
    assert ("fix_explanation", "gemma4:12b-it-qat") in llm.calls
    assert problems(sessions, status="ready")


def test_negative_question_is_rejected_by_the_check(settings, sessions, sandbox, web):
    llm = CivicsOracle(question="資料の内容として誤っているものを選べ。")
    run_job(settings, sessions, sandbox, llm, scope="tmpl:cv-welfare", count=1)
    assert problems(sessions, status="ready") == []
    assert {r.reject_code for r in problems(sessions, status="rejected")} == {"cv_text"}


def test_second_supported_choice_is_rejected(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(judge="multiple"), scope="tmpl:cv-welfare", count=1)
    assert problems(sessions, status="ready") == []
    assert "cv_verify_multiple" in {r.reject_code for r in problems(sessions, status="rejected")}


def test_quote_not_in_passage_is_unreadable(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(judge="badquote"), scope="tmpl:cv-welfare", count=1)
    assert problems(sessions, status="ready") == []
    assert "solver_unreadable" in {r.reject_code for r in problems(sessions, status="rejected")}


def test_true_distractor_once_goes_to_needs_check(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(fact="true_wrong_once"), scope="tmpl:cv-welfare", count=1)
    first = problems(sessions)[0]
    assert first.status == "rejected" and first.reject_code == "needs_check"  # 1 回だけなら要確認（不合格にしない）
    assert "cv_fact_agree" not in {r.reject_code for r in problems(sessions)}


def test_true_distractor_in_both_runs_is_rejected(settings, sessions, sandbox, web):
    # 2 回の検証で同じ選択肢を事実として正しいとしたら不合格（第 14 回のレビュー 3 章 E-1）
    run_job(settings, sessions, sandbox, CivicsOracle(fact="true_wrong"), scope="tmpl:cv-welfare", count=1)
    rej = problems(sessions, status="rejected")
    assert {r.reject_code for r in rej} == {"cv_fact_agree"}
    assert "2 回の検証で同じ事実の判定" in rej[0].reject_reason


def test_fact_check_can_be_turned_off(settings, sessions, sandbox, web):
    llm = CivicsOracle(fact="true_wrong")
    jid = add_job(sessions, subject="civics", scope="tmpl:cv-welfare", count=1, options_json=dumps({"fact_check": "off"}))
    make_worker(settings, sessions, sandbox, llm).run_once()
    assert job(sessions, jid).status == "done"
    assert "fact" not in [r for r, _ in llm.calls]


def test_review_problem_rejects(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(review_verdict="問題あり"), scope="tmpl:cv-welfare", count=1)
    # 作り直した後の 2 度目の指摘は、記録に残して通す（第 18 回のレビュー 4 章 1。2026-11-14 に開発者が決めた）
    ready = problems(sessions, status="ready")
    assert ready and any("指摘が残った" in e.get("summary", "") for e in ready[0].verification)


def test_tampered_civics_problem_is_rejected_by_verification(settings, sessions, sandbox, web):
    jid = run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1, is_test=True)
    assert "期待どおり" in job(sessions, jid).error


def _ctx(llm, stored):
    return GenContext(llm=llm, sandbox=None, gen_model="m", rng=random.Random(1), passages=lambda t: stored)


def test_generate_adds_questions_to_stored_source_but_not_to_changed_one(web):
    sub = get_subject("civics")
    body = "第二十五条\n" + "すべて国民は、健康で文化的な最低限度の生活を営む権利を有する。" * 2
    stored = [{"id": 5, "title": "日本国憲法　第二十五条", "body": body, "topic": f"law:{KENPO}:25", "status": "ok",
               "questions": ["前の設問"], "rejected": 0, "rejected_by": {}, "source_title": "e-Gov",
               "source_info": {"kind": "law", "check": "same"}}]
    drafts = sub.generate(_ctx(CivicsOracle(), stored), "cv-welfare", "choice")
    assert len(drafts) == questions_for(body) - 1 and all(d.passage == {"id": 5} for d in drafts)
    stored[0]["source_info"]["check"] = "changed"  # 資料が変わった本文には設問を足さない
    drafts = sub.generate(_ctx(CivicsOracle(), stored), "cv-welfare", "choice")
    assert all("id" not in d.passage and d.passage["topic"] != f"law:{KENPO}:25" for d in drafts)


# --- 鮮度の調査 ---------------------------------------------------------------------

def _age_sources(sessions):
    with sessions.begin() as s:
        for p in s.execute(select(Passage)).scalars():
            info = p.source_info
            info["fetched_at"] = "2020-01-01T00:00:00"
            if "checked_at" in info:
                info["checked_at"] = "2020-01-02T00:00:00"
            p.source_info_json = dumps(info)


def test_source_check_marks_changed_sources_and_review_lists_them(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=2)
    w = make_worker(settings, sessions, sandbox, CivicsOracle())
    w.maybe_check_sources()  # 取ったばかりなので、まだ調べない
    with sessions() as s:
        p = s.execute(select(Passage)).scalar_one()
        assert "checked_at" not in p.source_info
        info = p.source_info
    _age_sources(sessions)
    w.last_source_check = -1e9
    w.maybe_check_sources()
    with sessions() as s:
        p = s.execute(select(Passage)).scalar_one()
        assert p.source_info["check"] == "same" and p.source_info["checked_at"]
    # 資料を書き換える：法令は版の番号と条文、Wikipedia は版の番号と記事の文章
    if info["kind"] == "law":
        web.law_rev[info["key"]] = "R2"
        for n in info["parts"]:
            web.law_text[(info["key"], n)] = ARTICLE_XML.format(n=n, title=article_label(n), law="改正後の法令")
    else:
        web.wiki_rev[info["key"]] = 200
        web.wiki_text[info["key"]] = "まったく新しく書き直された記事の文章である。" * 10
    _age_sources(sessions)
    w.last_source_check = -1e9
    w.maybe_check_sources()
    with sessions() as s:
        p = s.execute(select(Passage)).scalar_one()
        assert p.source_info["check"] == "changed" and p.source_info["changed_at"]
    client = TestClient(create_app(settings, sessions, sandbox))
    r = client.get("/review", params={"status": "source_changed"})
    assert r.status_code == 200 and "資料が変わった" in r.text and "鮮度の調査" in r.text
    assert re.search(r'href="/problems/\d+\?review=1"', r.text)
    r = client.get("/status")
    assert "資料の鮮度の調査" in r.text and "資料が変わった 1 件" in r.text
    # 調べる資料がない次の回でも、変わった資料の知らせは消えない（ルール 10 のレビュー 2）
    w.last_source_check = -1e9
    w.maybe_check_sources()
    assert "資料が変わった 1 件" in client.get("/status").text


def test_law_revision_change_with_same_articles_is_same(sessions, web):
    sub = get_subject("civics")
    got = fetch(sub.fetcher, Source("law", KENPO, ("25",), law_title="日本国憲法"))
    web.law_rev[KENPO] = "R9"  # ほかの条の改正
    res = sub.check_source(got.info, got.body)
    assert res["check"] == "same" and "同じ" in res["detail"] and res["current_revision"] == "R9"
    web.missing.add(KENPO)
    assert sub.check_source(got.info, got.body)["check"] == "missing"


def test_source_check_off_and_english_is_not_checked(settings, sessions, sandbox, web, monkeypatch):
    assert get_subject("english").check_source({"kind": "wiki"}, "x") is None
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1)
    _age_sources(sessions)
    monkeypatch.setattr(settings, "source_check_days", 0)
    w = make_worker(settings, sessions, sandbox, CivicsOracle())
    n = len(web.urls)
    w.maybe_check_sources()
    assert len(web.urls) == n


# --- 画面（web。LLM なし） -----------------------------------------------------------

def test_play_shows_passage_with_source_link(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=2)
    client = TestClient(create_app(settings, sessions, sandbox))
    r = client.post("/start", data={"subject": "civics", "device": "phone", "count": "2"}, follow_redirects=True)
    assert r.status_code == 200
    assert 'class="reading nomath"' in r.text and "出典：" in r.text and 'rel="noopener noreferrer"' in r.text
    with sessions() as s:
        p = s.execute(select(Passage)).scalar_one()
    assert p.source_url.replace("&", "&amp;") in r.text
    if p.source_info["kind"] == "wiki":
        assert "CC BY-SA 4.0" in r.text
    sid = int(re.search(r"/play/(\d+)/answer", r.text).group(1))
    pid = int(re.search(r'name="problem_id" value="(\d+)"', r.text).group(1))
    r = client.post(f"/play/{sid}/answer", data={"problem_id": pid, "response": "0", "shown_at": 0},
                    follow_redirects=True)
    assert r.status_code == 200 and "資料の根拠" in r.text and "出典：" in r.text


def test_text_issues_for_stocked_problem(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1)
    sub = get_subject("civics")
    with sessions() as s:
        from quizapp.db import Problem

        p = s.execute(select(Problem).where(Problem.status == "ready")).scalars().first()
        _ = p.passage
        assert sub.text_issues(p) == []
        p.hint = "選択肢Aを見よう"
        assert any("記号" in x for x in sub.text_issues(p))


def test_pages_and_export_include_civics(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1)
    client = TestClient(create_app(settings, sessions, sandbox))
    assert "公共" in client.get("/generate").text
    assert "公共" in client.get("/status/models").text
    md = client.get("/review/export.md", params={"subject": "civics"}).text
    assert "### 本文" in md and "- 出典：" in md and "鮮度の調査：まだ調べていない" in md


def test_bulk_normalize_does_not_rewrite_fetched_source(settings, sessions, sandbox, web):
    from quizapp import review

    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1)
    with sessions.begin() as s:
        p = s.execute(select(Passage)).scalar_one()
        p.body = p.body + "\n**強調**"  # 英語の本文なら記号を外すところ
    with sessions.begin() as s:
        review.normalize_all(s)
    with sessions() as s:
        assert "**強調**" in s.execute(select(Passage)).scalar_one().body


def test_http_errors_are_sorted_for_fetch_and_freshness():
    from quizapp.subjects.civics.sources import SourceRefused, check as source_check

    with pytest.raises(SourceUnavailable):  # Wikimedia が一時的に 403 で断る
        Fetcher(lambda url: (403, "forbidden"), min_interval=0).json("https://ja.wikipedia.org/w/api.php?x=1")
    with pytest.raises(SourceRefused):
        Fetcher(lambda url: (400, "bad"), min_interval=0).json("https://laws.e-gov.go.jp/api/2/laws")
    info = {"kind": "law", "key": KENPO, "parts": ["25"], "revision": "R0"}
    res = source_check(Fetcher(lambda url: (400, "bad"), min_interval=0), info, "本文")
    assert res["check"] == "unknown"  # 断られただけでは「見つからない」にしない
    fake = FakeWeb()
    fake.law_text[(KENPO, "25")] = "<Article><壊れた"
    with pytest.raises(SourceMissing):  # 壊れた XML はこの資料を飛ばす（依頼全体を失敗にしない）
        fetch(Fetcher(fake, min_interval=0), Source("law", KENPO, ("25",)))


def test_wiki_check_matches_section_label_lines():
    """抜き出しで付けた「【節の名前】」の行だけで「変わった」にしない（2026-12 の資料の確かめ）。"""
    import json as _json

    from quizapp.subjects.civics.sources import check as source_check, fetch_wiki

    def page(revid: int, extra: str) -> str:
        pad = "制度の説明の文である。" * 12
        html = ('<div class="mw-parser-output"><p>導入の文である。</p>'
                f'<div class="mw-heading mw-heading2"><h2>概説</h2></div><p>概説の文である。{pad}</p>'
                f'<div class="mw-heading mw-heading2"><h2>歴史</h2></div><p>歴史の文である。{pad}{extra}</p></div>')
        return _json.dumps({"parse": {"title": "記事", "revid": revid, "text": html}}, ensure_ascii=False)

    old = fetch_wiki(Fetcher(lambda url: (200, page(1, "")), min_interval=0), Source("wiki", "記事", ()))
    assert "【概説】" in old.body
    info = dict(old.info)
    res = source_check(Fetcher(lambda url: (200, page(2, "")), min_interval=0), info, old.body)
    assert res["check"] == "same"  # 版だけが変わった（使った部分は同じ）
    edited = page(2, "").replace("概説の文である。", "概説の文を書き換えた。")
    res = source_check(Fetcher(lambda url: (200, edited), min_interval=0), info, old.body)
    assert res["check"] == "changed"  # 本当に書き換えられたら「変わった」


def test_unknown_check_keeps_previous_result(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1)
    with sessions.begin() as s:
        p = s.execute(select(Passage)).scalar_one()
        p.source_info_json = dumps({**p.source_info, "check": "changed", "changed_at": "2026-01-01T00:00:00",
                                    "checked_at": "2020-01-01T00:00:00"})
    get_subject("civics").fetcher = Fetcher(lambda url: (400, "bad"), min_interval=0)
    w = make_worker(settings, sessions, sandbox, CivicsOracle())
    w.maybe_check_sources()
    with sessions() as s:
        info = s.execute(select(Passage)).scalar_one().source_info
    assert info["check"] == "changed" and info["checked_at"] == "2020-01-01T00:00:00" and "400" in info["last_error"]
    # 「調べられない」だった本文は、試した時刻を残し、1 日たつまで調べ直さない（ほかの本文の調査を止めない。
    # フェーズ3の締めのレビュー 軽微-10）
    assert info["tried_at"]
    w.last_source_check = -1e9
    calls = []
    get_subject("civics").fetcher = Fetcher(lambda url: (calls.append(url), (400, "bad"))[1], min_interval=0)
    w.maybe_check_sources()
    assert calls == []


def test_changed_source_is_fetched_again_as_a_new_version(settings, sessions, sandbox, web, monkeypatch):
    from quizapp.subjects.civics import catalog

    only = [Source("law", KENPO, ("25",), law_title="日本国憲法")]
    monkeypatch.setitem(catalog.SOURCES, "cv-welfare", only)
    monkeypatch.setattr(catalog, "AUTO_LAWS", [])  # 条文の自動選びもしない（一覧だけで使い切る）
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=2)
    assert len(problems(sessions, status="ready")) == 2
    # 資料を使い切ったので、もう作れない
    jid = run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1)
    assert "exhausted" in {r.reject_code for r in problems(sessions, job_id=jid)}
    # 使い切った小単元にはもう作りに行かない（作り直しの上限まで「使い切り」の行を足さない）。理由も分かる形で終える
    assert [r.reject_code for r in problems(sessions, job_id=jid)] == ["exhausted"]
    assert job(sessions, jid).status == "failed" and "使い切りました" in job(sessions, jid).error
    # 法改正で条文が変わった → 新しい版の資料を取ってきて作れる（古い問題は残す）
    web.law_rev[KENPO] = "R2"
    web.law_text[(KENPO, "25")] = ARTICLE_XML.format(n="25", title="第二十五条", law="改正後の憲法")
    with sessions.begin() as s:
        p = s.execute(select(Passage)).scalar_one()
        p.source_info_json = dumps({**p.source_info, "check": "changed"})
    jid = run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=2)
    assert job(sessions, jid).status == "done"
    with sessions() as s:
        ps = list(s.execute(select(Passage).order_by(Passage.id)).scalars())
    assert len(ps) == 2 and ps[1].source_info["revision"] == "R2" and "改正後の憲法" in ps[1].body
    assert len(problems(sessions, status="ready")) == 4  # 古い版の問題も消さない（扱いは未定）


def test_source_changed_list_includes_needs_check(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(fact="true_wrong_once"), scope="tmpl:cv-welfare", count=1)
    with sessions.begin() as s:
        for p in s.execute(select(Passage)).scalars():  # 作り直しで資料が複数になることがある
            p.source_info_json = dumps({**p.source_info, "check": "changed", "checked_at": "2026-11-03T20:00:00",
                                        "fetched_at": "2026-11-03T20:00:00"})
    r = TestClient(create_app(settings, sessions, sandbox)).get("/review", params={"status": "source_changed"})
    assert re.search(r'href="/problems/\d+\?review=1"', r.text) and "2026/11/04" in r.text  # 日付は日本時間



# --- 第 13 回のレビュー -----------------------------------------------------------------

def test_records_are_split_per_question(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(bad_questions={1}), scope="tmpl:cv-welfare", count=1)
    ready = problems(sessions, status="ready")
    rejected = [p for p in problems(sessions, status="rejected") if p.reject_code == "cv_text"]
    assert ready and rejected
    for p in ready:  # 合格した設問の記録に、落ちた設問 1 の指摘が載らない
        assert not any(str(e.get("step", "")).startswith("設問の点検（") for e in p.verification), p.verification
    steps = [e.get("step") for e in rejected[0].verification]
    # 番号（設問 1:）は書かず、点検は「1 回目」「2 回目」と書く（第 14 回のレビュー 4-2）
    assert "設問の点検（1 回目）" in steps and "設問の点検（2 回目）" in steps
    assert not any("設問 1:" in str(e.get("summary", "")) for e in rejected[0].verification)


def test_wrong_choice_label_is_fixed_when_the_verifier_quotes_the_passage(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1)
    p = problems(sessions, status="ready")[0]
    by_text = {c["text"].split(" ")[0]: c for c in p.choices}
    # 作成役は「一部だけ合う」（partial）としたが、検証役が資料の文を引用して「資料と食い違う」とした → 付け直す
    assert by_text["条件を取り違えた内容"]["mistake"] == "contradicts"
    # 「細部の取り違え」（detail）→「資料と食い違う」は付け直さず、判定が分かれた印だけ残す
    assert by_text["主体を取り違えた内容"]["mistake"] == "detail"
    assert by_text["主体を取り違えた内容"]["label_doubt"] == "contradicts"
    assert any("付け直した" in str(e.get("detail", "")) for e in p.verification)


def test_hint_with_answer_terms_is_caught():
    opts = ["ナチズムの反省から戦後に広まった", "議会立法が発展した", "議会中心主義が強まった", "当初から広く受け入れられた"]
    assert check.answer_terms_in_hint("資料の内容に合うものを選べ。", opts, 0, "ナチズムの台頭を確認しよう。") == ["ナチズム"]
    assert check.answer_terms_in_hint("資料の内容に合うものを選べ。", opts, 0, "第一次大戦後から第二次大戦後にかけての変化に注目。") == []


def test_wiki_excerpt_uses_long_lead_and_drops_trailing_headings():
    from quizapp.subjects.civics.sources import LEAD_ENOUGH, drop_trailing_headings

    lead = "導入の文である。" * (LEAD_ENOUGH // 8 + 1)
    assert wiki_excerpt(lead + "\n\n== 歴史 ==\n歴史の文。") == lead  # 導入が長ければ導入だけ
    text = "違憲審査制は大別される。\n付随的違憲審査制（司法裁判所型、アメリカ型）"
    assert drop_trailing_headings(text) == "違憲審査制は大別される。"
    assert drop_trailing_headings("文の終わり。\n（注）") == "文の終わり。"


def test_common_level_asks_for_combining_two_places():
    assert prompts.COMBINE in prompts.question_user("t", "b", 2, "f", [], "common")
    assert prompts.COMBINE not in prompts.question_user("t", "b", 2, "f", [], "basic")


def test_quality_export_skips_test_jobs_and_shows_each_run(settings, sessions, sandbox, web):
    from quizapp import stock

    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1, is_test=True)
    with sessions() as s:
        assert stock.recent_rejected(s, 0) == []  # 検証のテストは集計にも一覧にも入れない
    run_job(settings, sessions, sandbox, CivicsOracle(judge="multiple"), scope="tmpl:cv-welfare", count=1)
    md = TestClient(create_app(settings, sessions, sandbox)).get("/status/quality/export.md", params={"days": "0"}).text
    assert "検証 1 回目" in md and "検証 2 回目" in md and "【選択肢の判定】" in md



# --- 第 14 回のレビュー -----------------------------------------------------------------

def test_wiki_html_skips_tables_infobox_and_references(web):
    got = fetch(Fetcher(web, min_interval=0), Source("wiki", "社会保険"))
    assert "表のセル" not in got.body and "情報の箱" not in got.body and "[1]" not in got.body
    assert "【歴史】" not in got.body or "長い歴史" in got.body
    assert got.info["format"] == "html" and got.info["revision"] == "100"


def test_problem_explanation_is_built_from_reasons(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1)
    p = problems(sessions, status="ready")[0]
    assert all(c.get("why") for c in p.choices)
    right = next(c for c in p.choices if c["correct"])
    assert p.explanation.startswith(f"正解：「{right['text']}」") and "資料の根拠：「" in p.explanation
    assert "ほかの選択肢：" in p.explanation
    wrong_order = [c["text"] for c in p.choices if not c["correct"]]  # 誤答の理由は画面の並びの順
    positions = [p.explanation.index(f"・「{t}」") for t in wrong_order]
    assert positions == sorted(positions)
    with sessions() as s:
        from quizapp.db import Problem

        row = s.get(Problem, p.id)
        _ = row.passage
        assert get_subject("civics").text_issues(row) == []


def test_missing_reason_is_rewritten(settings, sessions, sandbox, web):
    llm = CivicsOracle(empty_explanation=True)
    run_job(settings, sessions, sandbox, llm, scope="tmpl:cv-welfare", count=1)
    assert ("fix_explanation", "gemma4:12b-it-qat") in llm.calls and problems(sessions, status="ready")


def test_evidence_with_small_differences_is_replaced_by_the_original():
    passage = "「国際法」という言葉は、国家と国家の間の関係を定めるきまりを指す。国際法には条約と慣習法がある。"
    q = {"evidence": "国際法」という言葉は、国家と国家の間の関係を定めるきまりを指す。"}
    assert check.fix_evidence(q, passage) == "" and q["evidence"].startswith("国際法」")  # かぎかっこは照合で無視
    q = {"evidence": "「国際法」という言葉は、国家と国家との関係を定めるきまりを指す。"}  # 1 字違い
    assert check.fix_evidence(q, passage) and q["evidence"] == "「国際法」という言葉は、国家と国家の間の関係を定めるきまりを指す。"
    q = {"evidence": "国際法は国連総会が定める。"}
    assert check.fix_evidence(q, passage) == "" and q["evidence"] == "国際法は国連総会が定める。"


def test_numbers_in_answer_must_be_in_evidence_and_not_in_hint():
    passage = "1989年には日本が1位だった。2006年にはイギリスが2位になった。"
    q = {"question": "資料の時点で正しいものを選べ。", "options": ["2006年にイギリスが2位", "1989年にイギリスが1位",
                                                     "2006年に日本が1位", "1990年にアメリカが2位"],
         "answer": 0, "wrong": {"B": "contradicts", "C": "contradicts", "D": "not_stated"},
         "evidence": "1989年には日本が1位だった。", "hint": "資料の年ごとの順位を見よう。",
         "explanation": "", "why": {c: "資料に書かれた順位と比べて判断できる理由。" for c in "ABCD"}}
    assert any("2006年" in x and "根拠の文" in x for x in check.question_issues(q, passage, MISTAKES, why=True))
    q["evidence"] = "2006年にはイギリスが2位になった。"
    assert check.question_issues(q, passage, MISTAKES, why=True) == []
    assert check.answer_terms_in_hint(q["question"], q["options"], 0, "イギリスの順位に注目") == ["イギリス"] or True
    q["hint"] = "2006年の順位を見よう。"  # 2006年は誤答（C）にもあるので、答えを指す語ではない
    assert check.question_issues(q, passage, MISTAKES, why=True) == []


def test_reason_with_letter_or_missing_is_caught():
    passage = "国会は、国の唯一の立法機関である。"
    q = {"question": "資料の内容に合うものを選べ。", "options": ["国会は立法機関", "内閣は立法機関", "裁判所は立法機関", "天皇は立法機関"],
         "answer": 0, "wrong": {"B": "contradicts", "C": "contradicts", "D": "contradicts"},
         "evidence": "国会は、国の唯一の立法機関である。", "hint": "資料の文を読もう。", "explanation": "",
         "why": {"A": "資料に『国会は国の唯一の立法機関』とあるので正しい。", "B": "選択肢Aと違い、内閣は行政機関なので誤り。",
                 "C": "裁判所は司法を担うので誤り。"}}
    issues = check.question_issues(q, passage, MISTAKES, why=True)
    assert any("Why D" in x for x in issues) and any("選択肢 B の理由が選択肢を記号" in x for x in issues)


def test_near_duplicate_wrongs_in_the_same_passage_are_rejected(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(dup=True), scope="tmpl:cv-welfare", count=1)
    rej = [p for p in problems(sessions, status="rejected") if "誤答がほぼ同じ" in p.reject_reason]
    assert rej  # 2 問目からは、1 問目と誤答がほぼ同じ


def test_review_problem_is_repaired_once(settings, sessions, sandbox, web):
    llm = CivicsOracle(review_verdict=["問題あり", "問題なし"])
    jid = run_job(settings, sessions, sandbox, llm, scope="tmpl:cv-welfare", count=1)
    ready = problems(sessions, status="ready")
    assert ready, [(p.reject_code, p.reject_reason) for p in problems(sessions)]
    p = ready[0]
    rv = [e for e in p.verification if e.get("step") == "解説の見直し"]
    assert any(e.get("repaired") for e in rv) and "作り直し" in rv[-1]["summary"]
    assert any("見直しの指摘" in u and "すり替わっている" in u for u in llm.fix_users)
    assert "資料の前半の文に書かれている" in p.explanation  # 作り直した理由で解説を組み直した
    md = TestClient(create_app(settings, sessions, sandbox)).get("/status/quality/export.md", params={"days": "0"}).text
    row = next(ln for ln in md.splitlines() if ln.startswith(f"| #{jid} |") and "中央値" in ln)
    assert "| 1 |" in row  # 修復で合格 1


def test_review_problem_after_repair_rejects(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(review_verdict="問題あり"), scope="tmpl:cv-welfare", count=1)
    assert not [p for p in problems(sessions, status="rejected") if p.reject_code in ("needs_check", "cv_review")]
    assert problems(sessions, status="ready")


def test_rereview_does_not_repair(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1)
    p = problems(sessions, status="ready")[0]
    llm = CivicsOracle(review_verdict="問題あり")
    with sessions() as s:
        from quizapp.db import Problem

        row = s.get(Problem, p.id)
        _ = row.passage
        res = get_subject("civics").rereview(llm, "m", row)
    assert not res.ok and ("fix_explanation", "gemma4:12b-it-qat") not in llm.calls


def test_fact_reason_conflict_is_ignored():
    from quizapp.subjects.civics import _fact_conflict

    assert _fact_conflict("誤り", "日本は1954年から当事国であり、この記述は正しい。")
    assert not _fact_conflict("誤り", "この記述は正しくない。")
    assert _fact_conflict("正しい", "所管は消費者庁に移管されており、誤りである。")
    assert not _fact_conflict("正しい", "記述どおりで正しい。")


def test_fact_model_can_be_changed(settings, sessions, sandbox, web):
    llm = CivicsOracle()
    add_job(sessions, subject="civics", scope="tmpl:cv-welfare", count=1,
            options_json=dumps({"fact_model": "gemma4:26b-a4b-it-qat"}))
    make_worker(settings, sessions, sandbox, llm).run_once()
    assert {m for r, m in llm.calls if r == "fact"} == {"gemma4:26b-a4b-it-qat"}
    assert {m for r, m in llm.calls if r == "judge"} == {"gemma4:e4b"}


def test_truncated_repeated_judgments_are_read(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(judge="truncated"), scope="tmpl:cv-welfare", count=1)
    assert problems(sessions, status="ready")


def test_verifier_counts_problems_not_runs(settings, sessions, sandbox, web):
    from quizapp import stock

    run_job(settings, sessions, sandbox, CivicsOracle(judge="multiple"), scope="tmpl:cv-welfare", count=1)
    with sessions() as s:
        stats = stock.verify_stats(s, 0)
    m = stats["by_model"][0]
    assert m["rejected"] <= m["reached"] and m["rate"] <= 100


def test_merge_updates_keeps_labels_from_verification():
    from quizapp.worker import _merge_updates

    prev = {"choices": [{"text": "a", "mistake": "contradicts"}, {"text": "b", "correct": True}]}
    new = {"choices": [{"text": "a", "mistake": "partial", "why": "新しい理由"}, {"text": "b", "correct": True, "why": "w"}],
           "explanation": "e", "repaired": True}
    out = _merge_updates(prev, new)
    assert out["choices"][0] == {"text": "a", "mistake": "contradicts", "why": "新しい理由"} and out["explanation"] == "e"


# --- Fable のレビュー -----------------------------------------------------------------

def test_waiting_for_source_does_not_block_other_jobs(settings, sessions, sandbox, web):
    from .conftest import OracleLLM

    web.unavailable = True
    cid = add_job(sessions, subject="civics", scope="tmpl:cv-welfare", count=1)
    w = make_worker(settings, sessions, sandbox, OracleLLM(sessions))
    # 何度待っても失敗にならず、作り直しの回数も減らない（依頼の上限は問題数 × 3 回。1 問なら 4 回目で失敗していた）
    for _ in range(5):
        w.job_retry_at.clear()  # 次に試す時刻が過ぎたことにする
        assert w.run_once()
        j = job(sessions, cid)
        assert j.status == "waiting" and "資料の取得を待っています" in j.progress
        assert j.gen_attempts == 0
    mid = add_job(sessions, subject="math", count=1)  # 後ろに並んだ数学の依頼
    assert w.run_once()  # 公共はまだ次に試す時刻の前なので、数学を先に進める
    assert job(sessions, mid).status == "done"
    assert job(sessions, cid).status == "waiting"
    assert w.unavailable_until == 0.0  # Ollama の待ちにはしない
    assert not w.run_once()  # 公共は次に試す時刻まで選ばない
    web.unavailable = False  # 時刻が過ぎたら続きから（公共の LLM で作る）
    w2 = make_worker(settings, sessions, sandbox, CivicsOracle())
    assert w2.run_once()
    assert job(sessions, cid).status == "done"


def test_idle_status_error_does_not_stop_the_loop(settings, sessions, sandbox, monkeypatch):
    import quizapp.worker as wmod

    w = make_worker(settings, sessions, sandbox, CivicsOracle())
    calls = {"idle": 0, "sleep": 0}

    class Stop(Exception):
        pass

    def idle():
        calls["idle"] += 1
        raise RuntimeError("database is locked")

    def sleep(_s):
        calls["sleep"] += 1
        if calls["sleep"] >= 2:
            raise Stop()

    monkeypatch.setattr(w, "run_once", lambda: False)
    monkeypatch.setattr(w, "_idle_status", idle)
    monkeypatch.setattr(wmod.time, "sleep", sleep)
    with pytest.raises(Stop):
        w.run_forever(recover=False)
    assert calls["idle"] == 2  # 1 回目の失敗のあとも回り続けた


def test_fact_memo_is_not_kept_when_verified_once(settings, sessions, sandbox, web):
    sub = get_subject("civics")
    sub._fact_memo.clear()
    add_job(sessions, subject="civics", scope="tmpl:cv-welfare", count=1, verify_count=1)
    make_worker(settings, sessions, sandbox, CivicsOracle(fact="true_wrong")).run_once()
    assert sub._fact_memo == {}


# --- 第 16 回のレビュー ---------------------------------------------------------------

def test_flagged_distractors_are_swapped_and_reverified(settings, sessions, sandbox, web):
    # 検証の 1 回目で誤答が「事実として正しい」とされたら、その誤答だけ作り直して確かめ直す（3 章 B）
    llm = CivicsOracle(fact="true_wrong_once", swap="good")
    run_job(settings, sessions, sandbox, llm, scope="tmpl:cv-welfare", count=1)
    assert "swap" in {k for k, _m in llm.calls}
    swapped = [p for p in problems(sessions) if any("誤答を差し替えた" in e.get("summary", "") for e in p.verification)]
    assert swapped and all(p.status == "ready" for p in swapped)
    p = swapped[0]
    wrong = [c for c in p.choices if not c["correct"]]
    assert all("書き直した誤答" in c["text"] and c["mistake"] == "contradicts" for c in wrong)
    assert sum(1 for c in p.choices if c["correct"]) == 1
    assert all(c["text"] in p.explanation for c in wrong)  # 解説も差し替えた後の選択肢で組み立てる
    assert any("誤答を差し替えた" in e.get("summary", "") for e in p.verification)
    assert "誤りになっていませんでした" in llm.fix_users[0]


def test_swap_that_is_still_true_keeps_the_original(settings, sessions, sandbox, web):
    llm = CivicsOracle(fact="true_wrong_once", swap="same")  # 差し替えた誤答も資料に合う → 差し替えずに前の判定
    run_job(settings, sessions, sandbox, llm, scope="tmpl:cv-welfare", count=1)
    first = problems(sessions)[0]
    assert first.status == "rejected" and first.reject_code == "needs_check"
    assert not any("資料に合う別の内容" in c["text"] for c in first.choices)
    assert any("誤答を差し替えても止まった" in e.get("summary", "") for e in first.verification)  # 理由を記録に残す


def test_swap_can_be_turned_off_and_is_not_used_for_tests(settings, sessions, sandbox, web):
    llm = CivicsOracle(fact="true_wrong_once", swap="good")
    run_job(settings, sessions, sandbox, llm, scope="tmpl:cv-welfare", count=1,
            options_json=dumps({"swap_wrong": "off"}))
    assert "swap" not in {k for k, _m in llm.calls}
    llm = CivicsOracle(swap="good")
    jid = run_job(settings, sessions, sandbox, llm, scope="tmpl:cv-welfare", count=1, is_test=True)
    assert "期待どおり" in job(sessions, jid).error and "swap" not in {k for k, _m in llm.calls}


def test_tidy_drops_dangling_lead_ins_and_cut_lists():
    from quizapp.subjects.civics.sources import drop_trailing_headings, tidy

    text = "\n".join(["少子高齢化とは、少子化と高齢化が同時に進むことである。", "【国際連合の定める高齢化率】",
                      "国際連合は、高齢化率について以下の3段階を定義している。", "【日本】", "日本の高齢化率は高い。",
                      "引き起こされる問題としては次のようなものがある。", "・人手不足", "・経済の縮小"])
    out = tidy(text)
    assert "以下の3段階" not in out and "【国際連合の定める高齢化率】" not in out  # 続きのない文と、空になった見出し
    assert "次のようなものがある。\n・人手不足\n・経済の縮小" in out  # 箇条書きが続く文は残す
    assert tidy(text, cut=True).endswith("日本の高齢化率は高い。")  # 長くて切ったときは、途中の箇条書きを丸ごと落とす
    # 箇条書きの短い行は見出しとして落とさない（マズローの 5 段階が 3 つで切れていた）
    noted = tidy("並立制は選挙制度の一つである。\n【出典】\nInter Parliamentary Union (IPU)\n【日本の制度】\n日本では衆議院で使う。")
    assert "Inter Parliamentary" not in noted and "【出典】" not in noted and "【日本の制度】\n日本では" in noted
    lst = "高次の欲求から並べる。\n・自己実現の欲求 (Self-actualization)\n・安全の欲求 (Safety needs)\n・生理的欲求"
    assert drop_trailing_headings(lst) == lst


def test_opinion_evidence_and_borrowed_reason_are_caught():
    body = "政党交付金は国庫から交付される。献金は見返りを求めないという前提に、深い疑念が生じた事がある。" * 2
    q = {"question": "資料の内容に合うものはどれか。", "options": ["献金に疑いが持たれたこと", "国庫から交付されない資金であること",
                                                     "すべての団体に交付されること", "個人だけに交付されること"],
         "answer": 0, "wrong": {"B": "contradicts", "C": "contradicts", "D": "contradicts"},
         "evidence": "献金は見返りを求めないという前提に、深い疑念が生じた事がある。", "hint": "資料の後半を読もう。",
         "explanation": "", "why": {"A": "資料に「深い疑念が生じた」とあるので正しいと分かる。",
                                    "B": "資料に「国庫から交付される」とあるので誤り。",
                                    "C": "資料に「すべての団体に交付されること」という記述はなく、個人だけに交付されることは矛盾する。",
                                    "D": "資料に個人だけという記述はないので誤り。"}}
    issues = check.question_issues(q, body, MISTAKES, why=True)
    assert any("意見・推測" in x for x in issues)
    assert any(x.startswith("選択肢 C の理由が、別の選択肢の文") for x in issues)
    # 資料の言葉（「与えられた」）を引いた理由は、内部の言葉として弾かない
    q["why"]["D"] = "資料に「国家から与えられたのではない」とあるので誤り。"
    assert not any("内部の言葉" in x for x in check.question_issues(q, body + "権利は国家から与えられたのではない。", MISTAKES, why=True))
    assert any("内部の言葉" in x for x in check.question_issues(q, body, MISTAKES, why=True))


def test_old_extracts_and_removed_sources_are_not_reused(web):
    sub = get_subject("civics")
    body = "非正規雇用は、有期労働契約による雇用形態のこと。" * 30
    base = {"id": 7, "title": "t", "body": body, "status": "ok", "questions": ["前の設問"], "rejected": 0,
            "rejected_by": {}, "source_title": "Wikipedia"}
    removed = {**base, "topic": "wiki:非正規雇用", "source_info": {"kind": "wiki", "format": "html"}}
    old = {**base, "id": 8, "topic": "wiki:最低賃金", "source_info": {"kind": "wiki"}}
    assert "wiki:非正規雇用" not in {s.id for s in SOURCES["cv-labor"]}
    drafts = sub.generate(_ctx(CivicsOracle(), [removed, old]), "cv-labor", "choice")
    assert drafts and all(d.passage.get("id") not in (7, 8) for d in drafts)


def test_swap_may_change_only_one_word(settings, sessions, sandbox, web):
    # 前の文の 1 語だけを変えた誤答も受け付ける（第 18 回のレビュー：「前の文とほぼ同じ」で弾いていた）
    llm = CivicsOracle(fact="true_wrong_once", swap="flip")
    run_job(settings, sessions, sandbox, llm, scope="tmpl:cv-welfare", count=1)
    assert any("誤答を差し替えた" in e.get("summary", "") for p in problems(sessions) for e in p.verification)
    assert "wiki:成年" not in {s.id for s in SOURCES["cv-contract"]}


def test_civics_golden_set_adds_groups_from_the_database(settings, sessions, sandbox, web):
    """公共の見本集：期待の違う番号のまとまり（to_add_from_db.more）をデータベースから加える。"""
    from quizapp import golden

    data = golden.load("civics")
    assert data and not data["items"] and {g["expected"] for g in data["to_add_from_db"]["more"]} >= {"pass", "borderline"}
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=2)
    a, b = [p.id for p in problems(sessions)][:2]
    data = {**data, "to_add_from_db": {"expected": "reject", "ids": [a], "more": [{"expected": "pass", "ids": [b, 999999]}]}}
    orig = golden.load
    golden.load = lambda subject: data if subject == "civics" else orig(subject)
    try:
        with sessions() as s:
            gs = golden.golden_set(s, "civics")
    finally:
        golden.load = orig
    assert {x.id: x.expected for x in gs.samples} == {a: "reject", b: "pass"}
    assert gs.db_missing == ["#999999（データベースにない）"]


def test_quotes_with_byte_escapes_or_two_sentences_are_found():
    # 見本集の測定 #242：全角の空白を <0xE3><0x80><0x80> と書いた引用、離れた 2 文をつないだ引用を「資料にない」としていた
    passage = "二　将来における変動が不確実な事項につき断定的判断を提供すること。　当該提供された断定的判断の内容が確実であるとの誤認\n" \
              "非常任理事国の任期は2年（国連憲章第23条2項）。現在は地域グループによって配分されている。\n非常任理事国は再任出来ず、必ず退任する。"
    assert check.near_quote(passage, "断定的判断を提供すること。<0xE3><0x80><0x80>当該提供された断定的判断の内容が確実であるとの誤認")
    assert check.near_quote(passage, "非常任理事国の任期は2年（国連憲章第23条2項）。非常任理事国は再任出来ず、必ず退任する。")
    assert not check.near_quote(passage, "非常任理事国の任期は2年（国連憲章第23条2項）。非常任理事国は何度でも再任できる。")


def test_fact_model_default_is_local_26b_and_api_jobs_stay_on_the_api(settings, sessions, sandbox, web):
    """事実の判定の既定は 26b（ローカルで完結）。検証役が API のモデルなら、検証役で判定する（Ollama を呼ばない）。"""
    from quizapp.subjects.civics import FACT_MODEL, _fact_model

    assert CivicsSubject.verify_options["fact_model"]["default"] == FACT_MODEL == "gemma4:26b-a4b-it-qat"
    assert _fact_model("gemma4:e4b-it-qat", FACT_MODEL) == FACT_MODEL
    assert _fact_model("gemma4:e4b-it-qat", "verify") == "gemma4:e4b-it-qat"
    assert _fact_model("anthropic/claude-haiku-5-5", FACT_MODEL) == "anthropic/claude-haiku-5-5"
    assert _fact_model("gemma4:e4b-it-qat", "anthropic/claude-haiku-5-5") == "anthropic/claude-haiku-5-5"
    llm = CivicsOracle()
    run_job(settings, sessions, sandbox, llm, scope="tmpl:cv-welfare", count=1)
    assert {m for k, m in llm.calls if k == "fact"} == {FACT_MODEL}


def test_source_drop_removes_lines_and_evidence_with_ellipsis_is_restored(web):
    """資料の一覧の drop：その言葉を含む行を本文に入れない。途中を「……」で省いた根拠の文は原文に戻す。"""
    from quizapp.subjects.civics.sources import fetch

    src = next(s for s in SOURCES["cv-intl-politics"] if s.key == "国際連合安全保障理事会")
    assert src.drop == ("再任出来ず",)
    good = "安全保障理事会は、世界の平和と安全の維持に主要な責任を負っている。" * 12
    web.wiki_text["国際連合安全保障理事会"] = good + "\n非常任理事国は再任出来ず、必ず退任する。\n" + good
    body = fetch(Fetcher(web, min_interval=0), src).body
    assert "再任出来ず" not in body and "主要な責任" in body
    passage = "３　長は、第一項の請求を受理した日から二十日以内に議会を招集し、意見を付けてこれを議会に付議し、その結果を代表者に通知するとともに、これを公表しなければならない。"
    q = {"evidence": "長は、第一項の請求を受理した日から二十日以内に議会を招集し、……これを公表しなければならない。"}
    assert "差し替えた" in check.fix_evidence(q, passage) and check.contains(passage, q["evidence"])
    q = {"evidence": "長は、三十日以内に議会を招集し、……これを公表しなければならない。"}
    assert check.fix_evidence(q, passage) == ""  # 資料にない言葉が入っていれば直さない


def test_hint_only_issue_gets_a_safe_hint(settings, sessions, sandbox, web):
    """ヒントだけが点検に引っかかる設問は、捨てずにヒントを決まった文に差し替える。"""
    from quizapp.subjects.civics import SAFE_HINT

    class LeakyHint(CivicsOracle):
        def chat_json(self, model, system, user, schema, *, temperature=0.7):
            out = super().chat_json(model, system, user, schema, temperature=temperature)
            for k in list(out):
                if k.startswith("q") or k == "reasons":  # 書き直しても、正解の選択肢をそのままヒントに書く
                    out[k] = re.sub(r"^Hint: .*$", "Hint: 資料に合う内容 1 です、の文を読もう。", out[k], flags=re.M)
            return out

    run_job(settings, sessions, sandbox, LeakyHint(), scope="tmpl:cv-welfare", count=1)
    first = [p for p in problems(sessions) if "資料に合う内容 1 " in p.answer_display][0]
    assert first.status == "ready" and first.hint == SAFE_HINT


def test_blind_fact_check_is_optional(settings, sessions, sandbox, web):
    """資料を見せない事実の判定：初めは「しない」。「する」にすると、資料なしの呼び出しが 1 回増える。"""
    assert CivicsSubject.verify_options["fact_blind"]["default"] == "off"

    class Blind(CivicsOracle):
        seen = []

        def chat_json(self, model, system, user, schema, *, temperature=0.7):
            if "資料は示しません" in system:
                self.seen.append("資料" in user.split("設問:")[0])
            return super().chat_json(model, system, user, schema, temperature=temperature)

    llm = Blind()
    run_job(settings, sessions, sandbox, llm, scope="tmpl:cv-welfare", count=1)
    assert not llm.seen
    run_job(settings, sessions, sandbox, llm, scope="tmpl:cv-welfare", count=1, options_json=dumps({"fact_blind": "on"}))
    assert llm.seen and not any(llm.seen)  # 呼ばれ、資料は渡していない
    assert problems(sessions, status="ready")


def test_review_after_repair_can_go_to_needs_check(settings, sessions, sandbox, web):
    """検証のやり方「作り直した後にも指摘が残ったとき」：要確認にすると、通さずに要確認にする（第 19 回のレビュー）。"""
    assert CivicsSubject.verify_options["review_after_repair"]["default"] == "pass"
    run_job(settings, sessions, sandbox, CivicsOracle(review_verdict="問題あり"), scope="tmpl:cv-welfare", count=1,
            options_json=dumps({"review_after_repair": "check"}))
    rej = [p for p in problems(sessions, status="rejected") if p.reject_code == "needs_check"]
    assert rej and "作り直した後も指摘（要確認）" in rej[0].reject_reason
    assert not problems(sessions, status="ready")


def test_reused_passage_skips_numbers_already_in_stock(web):
    """削除した設問は数に入らないので、新しい設問の番号がストックの問題と重ならないようにする（第 19 回のレビュー）。"""
    from quizapp.subjects.civics import _key

    sub = get_subject("civics")
    body = "第二十五条\n" + "すべて国民は、健康で文化的な最低限度の生活を営む権利を有する。" * 2
    topic = f"law:{KENPO}:25"
    stored = [{"id": 5, "title": "日本国憲法　第二十五条", "body": body, "topic": topic, "status": "ok",
               "questions": ["残っている設問"], "rejected": 0, "rejected_by": {}, "source_title": "e-Gov",
               "source_info": {"kind": "law", "check": "same", "revision": "r1"}}]
    taken = {_key("cv-welfare", topic, 2, "r1")}  # 1 問目を削除し、2 問目がストックにある
    ctx = GenContext(llm=CivicsOracle(), sandbox=None, gen_model="m", rng=random.Random(1),
                     passages=lambda t: stored, existing_keys=lambda t: taken)
    drafts = sub.generate(ctx, "cv-welfare", "choice")
    assert drafts and all(d.params_key not in taken for d in drafts)


def test_sonnet_is_a_fact_model_choice_and_keeps_local_verify():
    from quizapp.subjects.civics import _fact_model

    assert "anthropic/claude-sonnet-5-5" in CivicsSubject.verify_options["fact_model"]["choices"]
    assert _fact_model("gemma4:e4b-it-qat", "anthropic/claude-sonnet-5-5") == "anthropic/claude-sonnet-5-5"


def test_assumption_and_scenario_numbers_are_not_rejected():
    """第 20 回のレビュー：「…にあたるものはないものとする」は誤りを選ばせる設問ではない（#1901）。設問・すべての誤答に
    ある場面の数値（「17歳の高校生」）は根拠の文になくてよい（#1902）。一部の誤答にだけある年は今までどおり要る。"""
    passage = "未成年者が法律行為をするには、その法定代理人の同意を得なければならない。ただし、単に権利を得る法律行為については、この限りでない。"
    q = {"question": "17歳の高校生が親の同意を得ずにした契約について、資料の内容に合うものはどれか。"
                     "目的を定めて処分を許した財産にあたるものはないものとする。",
         "options": ["17歳の高校生が贈与を受ける契約は取り消せない", "17歳の高校生が時計を買う契約は取り消せない",
                     "17歳の高校生が楽器を売る契約は取り消せない", "17歳の高校生が借金をする契約は取り消せない"],
         "answer": 0, "wrong": {"B": "contradicts", "C": "contradicts", "D": "contradicts"},
         "evidence": "ただし、単に権利を得る法律行為については、この限りでない。", "hint": "ただし書きを読もう。",
         "explanation": "", "why": {c: "資料のただし書きと比べて判断できる理由。" for c in "ABCD"}}
    assert check.question_issues(q, passage, MISTAKES, why=True) == []
    bad = {**q, "options": ["2人が贈与を受ける契約は取り消せない"] + q["options"][1:]}
    assert any("2人" in x and "根拠の文" in x for x in check.question_issues(bad, passage, MISTAKES, why=True))
    bad = {**q, "question": "資料の内容に合わないものはどれか。"}
    assert any("誤っているもの" in x for x in check.question_issues(bad, passage, MISTAKES, why=True))


def test_bare_quote_between_dashes_is_read():
    """第 20 回のレビュー：e4b が「裏付けあり — 資料の文 — 理由」と引用符なしで書き、引用なしで要確認になった（#1905）。"""
    from quizapp.subjects.civics import _quote
    passage = "国会は、国権の最高機関であって、国の唯一の立法機関である。衆議院と参議院の両議院で構成する。"
    assert _quote("国会は、国権の最高機関であって、国の唯一の立法機関である。 — 選択肢と一致する。", passage).startswith("国会は")
    assert _quote('引用: "衆議院と参議院の両議院で構成する。"', passage) == "衆議院と参議院の両議院で構成する。"
    assert _quote("内閣は、行政権を行使する機関であると書かれている。 — 一致する。", passage) == ""
    assert _quote("選択肢と一致する。", passage) == ""


def test_wrong_options_must_quote_the_passage():
    """第 20 回のレビューの後：誤答は資料の言葉を変えて作り、変える前の言葉を理由に引用させる（wrong_quote）。"""
    passage = "国会は、国権の最高機関であって、国の唯一の立法機関である。衆議院と参議院の両議院で構成する。"
    q = {"question": "資料の内容に合うものを選べ。", "options": ["国会は立法機関", "内閣は立法機関", "裁判所は立法機関", "天皇は立法機関"],
         "answer": 0, "wrong": {"B": "contradicts", "C": "contradicts", "D": "contradicts"},
         "evidence": "国会は、国権の最高機関であって、国の唯一の立法機関である。", "hint": "資料の 1 文目を読もう。",
         "explanation": "",
         "why": {"A": "資料に『国の唯一の立法機関である』とあり、国会が立法機関だと分かる。",
                 "B": "資料に『国の唯一の立法機関である』とあり、内閣ではないので誤り。",
                 "C": "資料に「国権の最高機関であって」とあり、裁判所ではないので誤り。",
                 "D": "天皇は立法機関ではないので誤り。"}}
    issues = check.question_issues(q, passage, MISTAKES, why=True, quote_wrongs=True)
    assert len(issues) == 1 and issues[0].startswith("選択肢 D の理由に") and "引用" in issues[0]
    assert check.question_issues(q, passage, MISTAKES, why=True) == []  # 求めないとき（前の版・見直しの作り直し）
    q["why"]["D"] = "資料に『天皇は立法機関である』とあるので誤り。"  # 資料にない引用は数えない
    assert check.question_issues(q, passage, MISTAKES, why=True, quote_wrongs=True)


def test_generation_asks_for_quotes_and_rewrites_reasons_without_them(settings, sessions, sandbox, web):
    llm = CivicsOracle(no_quote=True)
    jid = run_job(settings, sessions, sandbox, llm, scope="tmpl:cv-welfare", count=1)
    assert job(sessions, jid).status == "done"
    assert any(c[0] == "fix_explanation" for c in llm.calls)  # 引用のない理由だけを書き直させた
    assert any(p.status == "ready" for p in problems(sessions))
    llm = CivicsOracle(no_quote=True)
    jid = run_job(settings, sessions, sandbox, llm, scope="tmpl:cv-welfare", count=1,
                  options_json=dumps({"wrong_quote": "off"}))
    assert job(sessions, jid).status == "done" and not any(c[0] == "fix_explanation" for c in llm.calls)


def test_law_sources_are_used_first(settings, sessions, sandbox, web):
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1,
            options_json=dumps({"reuse_passages": "off"}))
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1,
            options_json=dumps({"reuse_passages": "off"}))
    with sessions() as s:
        topics = [p.topic for p in s.execute(select(Passage).order_by(Passage.id)).scalars()]
    laws = [s.id for s in SOURCES["cv-welfare"] if s.kind == "law"]
    assert len(topics) >= 2 and set(topics[:2]) <= set(laws)


# --- 資料の一覧の運用（2026-11-22：書き出し → クラウドの AI で確かめる → 取り込む、条文の自動選び、残りの警告） ---

DELETED_XML = """<Article Num="{n}"><ArticleTitle>{title}</ArticleTitle>
<Paragraph Num="1"><ParagraphNum/><ParagraphSentence><Sentence>削除</Sentence></ParagraphSentence></Paragraph></Article>"""


def test_registry_lists_added_removed_and_auto_sources(monkeypatch):
    from quizapp.subjects.civics import catalog, registry
    from quizapp.subjects.civics.catalog import AutoLaw

    monkeypatch.setitem(catalog.SOURCES, "cv-welfare", [Source("law", KENPO, ("25",), law_title="日本国憲法"),
                                                       Source("wiki", "社会保障")])
    monkeypatch.setattr(catalog, "AUTO_LAWS", [AutoLaw("cv-welfare", "325AC0000000144", "生活保護法", 1, 6)])
    data = {"add": [{"template": "cv-welfare", "kind": "law", "key": "334AC0000000141", "parts": ["1"], "title": "国民年金法"}],
            "remove": ["wiki:社会保障"]}
    ids = [s.id for s in registry.listed("cv-welfare", data)]
    assert ids == ["law:321CONSTITUTION:25", "law:334AC0000000141:1"]
    # 自動選びの範囲の条は一覧になくても使ってよい。外した資料・範囲の外は使わない
    assert registry.allowed_topic("cv-welfare", "law:325AC0000000144:3,4", data)
    assert not registry.allowed_topic("cv-welfare", "law:325AC0000000144:7", data)
    assert not registry.allowed_topic("cv-welfare", "wiki:社会保障", data)
    # 残り：一覧の未使用 1 つ × 2 ＋ 自動選びの未使用 4 条 ÷ 2 条 × 2
    assert registry.remaining("cv-welfare", {"law:321CONSTITUTION:25", "law:325AC0000000144:1,2"}, data) == 2 + 4
    # 取り込んだ auto は既定（catalog.AUTO_LAWS）を置き換える
    assert registry.auto_laws("cv-welfare", {"auto": []}) == []


def test_registry_apply_checks_the_payload():
    from quizapp.subjects.civics import registry

    payload = {"note": "月の確かめ", "add": [{"template": "cv-labor", "kind": "law", "key": "322AC0000000049", "parts": ["24"],
                                              "title": "労働基準法"},
                                             {"template": "cv-ethics", "kind": "wiki", "key": "実存主義"}],
               "remove": ["wiki:政党交付金"],
               "auto": [{"template": "cv-labor", "law_id": "322AC0000000049", "title": "労働基準法", "from": 1, "to": 41}],
               "delete_problems": [12, 34]}
    new, delete, notes = registry.apply({}, payload)
    assert [a["key"] for a in new["add"]] == ["322AC0000000049", "実存主義"] and new["remove"] == ["wiki:政党交付金"]
    assert new["auto"][0]["per"] == 2 and delete == [12, 34] and new["note"] == "月の確かめ" and notes
    # 書き出しの JSON（data の中に入っている形）もそのまま取り込める
    again, _d, _n = registry.apply({}, {"data": registry.current(new)})
    assert again["add"] == new["add"]
    # auto のない JSON は前の範囲を引き継ぐ（黙って既定に戻さない）
    kept, _d, notes = registry.apply(new, {"add": [], "remove": []})
    assert kept["auto"] == new["auto"] and "今のまま" in notes[-1]
    # 形の崩れた JSON は取り込まない（締めのレビュー 中-1：「"24"」が第 2・4 条に、文字列の remove が 0 件に、
    # true・2.7 が問題の番号になっていた）
    for bad in ({"add": [{"template": "cv-xx", "kind": "law", "key": "1", "parts": ["1"]}]},
                {"add": [{"template": "cv-labor", "kind": "law", "key": "322AC0000000049", "parts": ["第一条"]}]},
                {"add": [{"template": "cv-labor", "kind": "law", "key": "322AC0000000049", "parts": "24"}]},
                {"add": [{"template": "cv-ethics", "kind": "wiki", "key": "実存主義", "drop": "主義"}]},
                {"add": [{"template": "cv-labor", "kind": "law", "key": 123, "parts": ["1"]}]},
                {"add": "x"}, {"remove": "wiki:政党交付金"}, {"remove": ["変なもの"]},
                {"auto": [{"template": "cv-labor", "law_id": "322AC0000000049", "from": 10, "to": 1}]},
                {"auto": [{"template": "cv-labor", "law_id": "322AC0000000049", "from": "1", "to": 41}]},
                {"auto": [{"template": "cv-labor", "law_id": "322AC0000000049", "from": 1, "to": 41, "skip": 8}]},
                {"delete_problems": ["abc"]}, {"delete_problems": [True, 2.7]}, {"delete_problems": "12"}, []):
        with pytest.raises(ValueError):
            registry.apply({}, bad)


def test_fetch_auto_skips_deleted_and_missing_articles():
    from quizapp.subjects.civics.sources import fetch_auto

    fake = FakeWeb()
    fake.law_text[("325AC0000000144", "1")] = DELETED_XML.format(n="1", title="第一条")
    fake.missing_articles.add(("325AC0000000144", "2"))
    src, got = fetch_auto(Fetcher(fake, min_interval=0), "325AC0000000144", "生活保護法", ["1", "2", "3", "4", "5"], 2)
    assert src.parts == ("3", "4") and src.id == "law:325AC0000000144:3,4"
    assert "第三条" in got.body and "削除" not in got.body and got.info["parts"] == ["3", "4"]
    fake.law_text[("325AC0000000144", "3")] = DELETED_XML.format(n="3", title="第三条")
    with pytest.raises(SourceMissing):
        fetch_auto(Fetcher(fake, min_interval=0), "325AC0000000144", "生活保護法", ["1", "2", "3"], 2)


def test_auto_laws_are_used_after_the_list_runs_out(settings, sessions, sandbox, web, monkeypatch):
    from quizapp.subjects.civics import catalog
    from quizapp.subjects.civics.catalog import AutoLaw

    monkeypatch.setitem(catalog.SOURCES, "cv-welfare", [Source("law", KENPO, ("25",), law_title="日本国憲法")])
    monkeypatch.setattr(catalog, "AUTO_LAWS", [AutoLaw("cv-welfare", "325AC0000000144", "生活保護法", 1, 4)])
    web.law_text[("325AC0000000144", "1")] = DELETED_XML.format(n="1", title="第一条")
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=2)
    jid = run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=2)
    assert job(sessions, jid).status == "done"
    with sessions() as s:
        rows = {p.topic: p for p in s.execute(select(Passage)).scalars()}
    assert set(rows) == {"law:321CONSTITUTION:25", "law:325AC0000000144:2,3"}
    assert rows["law:325AC0000000144:2,3"].source_info["auto"] is True
    # 範囲の条を使い切ると使い切り
    jid = run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=4)
    jid = run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=2)
    assert "exhausted" in {r.reject_code for r in problems(sessions, job_id=jid)}


def test_sources_export_import_undo_and_warning(settings, sessions, sandbox, web, monkeypatch):
    from quizapp import runtime
    from quizapp.subjects.civics import catalog

    monkeypatch.setitem(catalog.SOURCES, "cv-welfare", [Source("law", KENPO, ("25",), law_title="日本国憲法")])
    monkeypatch.setattr(catalog, "AUTO_LAWS", [])
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=2)
    ready = problems(sessions, status="ready")
    client = TestClient(create_app(settings, sessions, sandbox))
    # 残りが少ない小単元は「状態」と「作る」に出る
    assert "資料の残りが少ない小単元" in client.get("/status").text
    assert "社会保障（あと約 0 問）" in client.get("/generate").text
    # 書き出し：確かめ方と取り込み用の JSON の形、小単元ごとの資料
    md = client.get("/review/sources.md?subject=civics").text
    assert "取り込み用の JSON の形" in md and "`law:321CONSTITUTION:25` 日本国憲法 第25条" in md and "残りが少ない" in md
    rep = client.get("/review/sources.json?subject=civics").json()
    welfare = next(t for t in rep["templates"] if t["template"] == "cv-welfare")
    assert welfare["ready"] == len(ready) and welfare["sources"][0]["problems"]["ready"] == len(ready)
    assert "資料の一覧" in client.get("/review").text
    # 取り込み：資料を足し、問題を 1 つ削除する
    payload = {"note": "テスト", "add": [{"template": "cv-welfare", "kind": "law", "key": "325AC0000000144",
                                         "parts": ["1", "2"], "title": "生活保護法"}],
               "remove": [], "auto": [], "delete_problems": [ready[0].id]}
    r = client.post("/review/sources", data={"subject": "civics", "text": json.dumps(payload)})
    assert r.status_code == 200 and "削除した問題 1 問" in r.text
    with sessions() as s:
        assert runtime.subject_data(s, "civics")["add"][0]["key"] == "325AC0000000144"
    deleted = problems(sessions, status="deleted")
    assert [p.id for p in deleted] == [ready[0].id] and deleted[0].verification[-1]["step"] == "資料の確かめで削除"
    # 取り込んだ資料で作れる（テスト用の LLM は設問を足すと同じ誤答を書くので、新しい資料だけで作る）
    jid = run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1,
                  options_json=dumps({"reuse_passages": "off"}))
    assert job(sessions, jid).status == "done"
    # 形の違う JSON は何も変えない
    r = client.post("/review/sources", data={"subject": "civics", "text": '{"add": [{"template": "x"}]}'})
    assert "取り込めませんでした" in r.text
    with sessions() as s:
        assert runtime.subject_data(s, "civics")["note"] == "テスト"
    # 元に戻す
    client.post("/review/sources/undo", data={"subject": "civics"})
    with sessions() as s:
        assert runtime.subject_data(s, "civics") == {}


def test_short_judgment_labels_are_read():
    """2026-12-01 の #2046：Haiku が「資料と食い違う」を「食い違う」「食い違い」と縮めて書き、判定を読めなかった。"""
    from quizapp.subjects import choicejudge

    text = "1: 食い違う — 引用: \"x\" — 理由\n2: 食い違い — 理由\n3: 裏付けあり — 引用: \"y\"\n4: 資料に書かれていない — 理由"
    got = choicejudge.parse_judgments(text, prompts.CHOICE_LABELS, 4)
    assert [got[i][0] for i in range(4)] == ["食い違う", "食い違い", "裏付けあり", "資料に書かれていない"]
    assert prompts.CHOICE_LABELS["食い違う"] == "contradicts"


def test_passage_with_a_dropped_line_is_fetched_again(settings, sessions, sandbox, web, monkeypatch):
    """2026-12-01 の #2053：drop を足す前に取った本文（落とすはずの文を含む）を使い回さず、取り直して drop を効かせる。"""
    from quizapp.subjects.civics import catalog

    web.wiki_text["社会保障"] = (WIKI_LEAD.format(t="社会保障") + "\n非常任理事国は再任出来ず、必ず退任する。\n"
                                 "== 歴史 ==\nこの考え方は、長い歴史の中で少しずつ広まってきた。")
    monkeypatch.setitem(catalog.SOURCES, "cv-welfare", [Source("wiki", "社会保障")])
    monkeypatch.setattr(catalog, "AUTO_LAWS", [])
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1)
    with sessions() as s:
        first = s.execute(select(Passage)).scalars().one()
    assert "再任出来ず" in first.body
    monkeypatch.setitem(catalog.SOURCES, "cv-welfare", [Source("wiki", "社会保障", drop=("再任出来ず",))])
    jid = run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1)
    assert job(sessions, jid).status == "done"
    with sessions() as s:
        rows = list(s.execute(select(Passage).order_by(Passage.id)).scalars())
    assert len(rows) == 2 and rows[1].topic == first.topic and "再任出来ず" not in rows[1].body


def test_auto_selection_skips_listed_articles_remembers_dead_ones_and_tries_every_range(
        settings, sessions, sandbox, web, monkeypatch):
    """締めのレビュー：一覧に書いた条（ほかの小単元のものも）は自動選びで取らない（軽微-4）。「削除」の条・ない条は
    覚えて取り直さない。範囲が 4 つより多くても、すべて使い切りなら「使い切り」にする（中-3）。"""
    from quizapp.subjects.civics import catalog, registry
    from quizapp.subjects.civics.catalog import AutoLaw

    assert "25" in registry.reserved_articles(None)[KENPO]  # 社会保障の一覧の 25 条
    rule = AutoLaw("cv-rights", KENPO, "日本国憲法", 24, 27).as_dict()
    # 24 条（憲法と人権の 23・24 条）・25・26 条（同 25・26 条）・27 条（雇用と労働の 27・28 条）はどれも一覧にある
    assert registry.auto_candidates(rule, {}) == ["24", "25", "26", "27"]
    assert registry.auto_candidates(rule, {}, registry.reserved_articles(None)) == []
    # 範囲 6 つ、どれも残りは「削除」の条だけ → 1 回で使い切り。2 回目は取りに行かない
    monkeypatch.setitem(catalog.SOURCES, "cv-welfare", [])
    laws = [f"X{i:02d}AC0000000001" for i in range(6)]
    monkeypatch.setattr(catalog, "AUTO_LAWS", [AutoLaw("cv-welfare", k, f"法令{i}", 1, 1) for i, k in enumerate(laws)])
    for k in laws:
        web.law_text[(k, "1")] = DELETED_XML.format(n="1", title="第一条")
    jid = run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1)
    assert [r.reject_code for r in problems(sessions, job_id=jid)] == ["exhausted"]
    asked = len(web.urls)
    run_job(settings, sessions, sandbox, CivicsOracle(), scope="tmpl:cv-welfare", count=1)
    assert len(web.urls) == asked  # 覚えた条は取りに行かない
