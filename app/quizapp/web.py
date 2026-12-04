"""画面（FastAPI）。

設計の原則：ここでは LLM（Ollama）を一切呼ばない。問題はストックから出し、採点は
選択式なら選んだ選択肢、キーボード入力なら sandbox の sympy で行う。Ollama の状態は
worker が kv 表に書いたものを表示するだけ。デスクトップの電源が切れていても全部の画面が動く。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote as quote_url
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from . import backup, golden, review, runtime, stock
from .config import Settings
from .datadir import ensure_or_exit
from .db import (
    DEFAULT_USER_ID,
    Attempt,
    Job,
    Passage,
    Problem,
    StudySession,
    dumps,
    init_db,
    kv_json,
    kv_updated_at,
    utcnow,
)
from .sandbox_client import SandboxClient
from .subjects import all_subjects, get_subject
from .subjects.base import DEVICES, FORMATS, LEVELS, Grade, Subject, join_scope, split_scope

BASE = Path(__file__).resolve().parent
MAX_SESSION = 50
MAX_JOB = 50
MAX_DURATION_MS = 3 * 60 * 60 * 1000
JOB_STATUS = {
    "pending": "順番待ち", "running": "処理中", "waiting": "待機中（つながるのを待っています）", "done": "完了",
    "partial": "一部完了", "failed": "失敗", "cancelling": "取り消し中", "cancelled": "取り消し済み",
}


def _nomath(subject_id: str) -> str:
    """$…$ を数式として表示しない科目（英語の「$20」など）の要素に付ける class（app.js の renderMath が飛ばす）。"""
    sub = get_subject(subject_id)
    return "nomath" if sub is not None and not sub.math_text else ""


def _failure(problem: Problem) -> dict[str, Any]:
    """不合格の問題の、落ちた段階の記録（モデル名と生の出力を含む）。"""
    for entry in reversed(problem.verification):
        if not entry.get("ok"):
            return entry
    return {}


def _date_text(value: str) -> str:
    """「2026-10-21」の形の日付だけを通す（ほかは空）。"""
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").strftime("%Y-%m-%d") if value and value.strip() else ""
    except ValueError:
        return ""


def _int(value: str, default: int) -> int:
    try:
        return int(str(value).strip())
    except ValueError:
        return default


def _ms(dt: datetime) -> int:
    return int(dt.replace(tzinfo=timezone.utc).timestamp() * 1000)


def _from_ms(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).replace(tzinfo=None)


def create_app(settings: Settings | None = None, sessions: sessionmaker[Session] | None = None,
               sandbox: Any = None) -> FastAPI:
    settings = settings or Settings()
    if sessions is None:
        ensure_or_exit(settings.data_dir, skip=settings.skip_data_check)
        sessions = init_db(settings.database_path)
    sandbox = sandbox if sandbox is not None else SandboxClient(settings.sandbox_url)
    tz = ZoneInfo(settings.timezone)

    app = FastAPI(title="ai-quiz", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
    templates = Jinja2Templates(directory=BASE / "templates")

    def localtime(dt: datetime | None, fmt: str = "%m/%d %H:%M") -> str:
        if dt is None:
            return ""
        return dt.replace(tzinfo=timezone.utc).astimezone(tz).strftime(fmt)

    def seconds(ms: int | None) -> str:
        if ms is None:
            return ""
        sec = ms // 1000
        return f"{sec // 60}分{sec % 60:02d}秒" if sec >= 60 else f"{sec}秒"

    templates.env.filters["localtime"] = localtime
    templates.env.filters["seconds"] = seconds
    templates.env.filters["epochlocal"] = lambda t: localtime(
        datetime.fromtimestamp(t, tz=timezone.utc).replace(tzinfo=None), "%m/%d %H:%M:%S") if t else ""
    templates.env.filters["isolocal"] = lambda text: localtime(datetime.fromisoformat(text)) if text else ""
    # 日付だけ（日本時間）。資料を取った日など（UTC で保存した ISO 形式の文字列）
    templates.env.filters["isodate"] = lambda text: localtime(datetime.fromisoformat(text), "%Y/%m/%d") if text else ""
    templates.env.globals.update(FORMATS=FORMATS, DEVICES=DEVICES, LEVELS=LEVELS, subjects=all_subjects,
                                 get_subject=get_subject, JOB_STATUS=JOB_STATUS, failure=_failure, nomath=_nomath)

    def render(request: Request, name: str, status_code: int = 200, **ctx: Any) -> Response:
        return templates.TemplateResponse(request, name, ctx, status_code=status_code)

    def redirect(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    def subject_or_404(subject_id: str) -> Subject:
        subject = get_subject(subject_id)
        if subject is None:
            raise HTTPException(404, "科目が見つかりません")
        return subject

    def problem_or_404(s: Session, problem_id: int) -> Problem:
        problem = s.get(Problem, problem_id)
        if problem is None:
            raise HTTPException(404, "問題が見つかりません")
        return problem

    def user_id(_request: Request) -> int:
        return DEFAULT_USER_ID  # 利用者の切り替え画面は後のフェーズ

    def scope_options(subject: Subject) -> list[dict[str, Any]]:
        return [{"id": u.id, "label": u.label,
                 "subunits": [{"id": su.id, "label": su.label, "formats": list(su.formats), "level": su.level}
                              for su in u.subunits]}
                for u in subject.units()]

    def form_scope(subject: Subject, values: list[str]) -> str:
        """チェックした単元・小単元（"unit:…" / "tmpl:…"）を 1 つの範囲の文字列に。何もなければ科目全体（""）。

        単元を選ぶと画面ではその小単元にもチェックが付くので、選んだ単元に入る小単元は省く。
        """
        parts = [p for v in values for p in split_scope(v)]
        units = {p[5:] for p in parts if p.startswith("unit:")}
        found = subject.subunit_map()
        return join_scope([p for p in parts
                           if not (p.startswith("tmpl:") and p[5:] in found and found[p[5:]][0].id in units)])

    def form_levels(values: list[str]) -> str:
        levels = [v for v in values if v]
        if any(v not in LEVELS for v in levels):
            raise HTTPException(400, "レベルの選び方が正しくありません")
        return ",".join(dict.fromkeys(levels))

    def picker_data(s: Session, uid: int) -> dict[str, Any]:
        """解き始め・作成依頼の範囲の選び方と、小単元 × 形式ごとの未出題のストック数（画面の JavaScript が使う）。"""
        counts = stock.unseen_counts(s, uid)
        return {sub.id: {"name": sub.name, "units": scope_options(sub), "formats": list(sub.formats),
                         "counts": {f"{t}|{f}": n for (sid, t, f), n in counts.items() if sid == sub.id}}
                for sub in all_subjects()}

    def api_info(s: Session) -> dict[str, Any]:
        """API の設定（worker が kv に書いたもの）と、今月の利用額・上限。"""
        info = kv_json(s, "api", {}) or {}
        monthly, per_job = runtime.api_limits(settings, s)
        spent = runtime.api_spend(s).get(runtime.month_key(settings), 0.0)
        return {"configured": bool(info.get("configured")), "models": list(info.get("models") or []),
                "monthly": monthly, "per_job": per_job, "spent": spent, "month": runtime.month_key(settings),
                "worker": kv_json(s, "worker_api", {}) or {}}

    def review_ok(request: Request) -> bool:
        return review.allowed(settings.review_password, request.cookies.get(review.COOKIE))

    # --- ホーム（解き始め） --------------------------------------------------

    @app.get("/")
    def home(request: Request, msg: str = "") -> Response:
        uid = user_id(request)
        with sessions() as s:
            summary = stock.stock_summary(s, uid, settings.low_stock)
            data = picker_data(s, uid)
        return render(request, "home.html", summary=summary, data=data,
                      device=request.cookies.get("device", "phone"), msg=msg)

    @app.post("/start")
    def start(request: Request, subject: str = Form(...), scope: Annotated[list[str], Form()] = [],  # noqa: B006
              levels: Annotated[list[str], Form()] = [], device: str = Form("phone"),  # noqa: B006
              count: str = Form("20")) -> Response:
        sub = subject_or_404(subject)
        scope_s, levels_s = form_scope(sub, scope), form_levels(levels)
        if device not in DEVICES or not sub.scope_valid(scope_s):
            raise HTTPException(400, "選び方が正しくありません")
        count_n = max(1, min(MAX_SESSION, _int(count, 20)))
        with sessions.begin() as s:
            ids = stock.build_session(s, user_id(request), sub, scope_s, device, count_n, settings.retry_percent,
                                      levels=levels_s)
            if not ids:
                return redirect("/?msg=empty")
            row = StudySession(user_id=user_id(request), subject=sub.id, scope=scope_s, levels=levels_s,
                               device=device, problem_ids_json=dumps(ids), requested=count_n)
            s.add(row)
            s.flush()
            sid = row.id
        resp = redirect(f"/play/{sid}")
        resp.set_cookie("device", device, max_age=365 * 24 * 3600, samesite="lax")
        return resp

    # --- 解く ---------------------------------------------------------------

    def load_session(s: Session, sid: int) -> StudySession:
        row = s.get(StudySession, sid)
        if row is None:
            raise HTTPException(404, "セットが見つかりません")
        return row

    def answered_ids(s: Session, sid: int) -> set[int]:
        return set(s.execute(select(Attempt.problem_id).where(Attempt.session_id == sid)).scalars())

    @app.get("/play/{sid}")
    def play(request: Request, sid: int, msg: str = "") -> Response:
        with sessions.begin() as s:
            row = load_session(s, sid)
            done = answered_ids(s, sid)
            ids = row.problem_ids
            for pos, pid in enumerate(ids):
                if pid in done:
                    continue
                problem = s.get(Problem, pid)
                if problem is None or problem.reported or problem.status != "ready":
                    continue  # 「おかしい？」が押された問題は飛ばす
                if row.current_problem_id != pid:  # 初めて表示した時刻を残す（読み込み直しでは更新しない）
                    row.current_problem_id, row.current_shown_at = pid, utcnow()
                _ = problem.passage
                return render(request, "play.html", session=row, problem=problem, pos=pos + 1,
                              total=len(ids), shown_at=_ms(row.current_shown_at), msg=msg, value="",
                              subject=get_subject(problem.subject), retry_message="", hint_viewed=0)
            attempts = list(s.execute(select(Attempt).where(Attempt.session_id == sid)
                                      .order_by(Attempt.id)).scalars())
        correct = sum(1 for a in attempts if a.is_correct)
        return render(request, "summary.html", session=row, attempts=attempts, correct=correct,
                      subject=get_subject(row.subject))

    @app.post("/play/{sid}/answer")
    def answer(request: Request, sid: int, problem_id: int = Form(...), response: str = Form(""),
               shown_at: int = Form(0), hint_viewed: int = Form(0), action: str = Form("answer")) -> Response:
        uid = user_id(request)
        now = utcnow()
        with sessions() as s:
            row = load_session(s, sid)
            if problem_id not in row.problem_ids:
                raise HTTPException(400, "このセットの問題ではありません")
            if problem_id in answered_ids(s, sid):
                return redirect(f"/play/{sid}")
            problem = problem_or_404(s, problem_id)
            subject = subject_or_404(problem.subject)
            gave_up = action == "giveup"
            if gave_up:
                grade = Grade(False, response_display="（わからない）")
            else:
                grade = subject.grade(sandbox, problem, response)
            if grade.retry_message:
                ids = row.problem_ids
                return render(request, "play.html", status_code=422, session=row, problem=problem,
                              pos=ids.index(problem_id) + 1, total=len(ids), shown_at=shown_at, msg="",
                              value=response, subject=subject, retry_message=grade.retry_message,
                              hint_viewed=hint_viewed)
            prev = s.execute(select(func.count()).select_from(Attempt).where(
                Attempt.user_id == uid, Attempt.problem_id == problem_id)).scalar_one()
        # かかった時間はサーバーの時計で測る（最初に表示した時刻から）。古いページから送られたときは画面の値を使う
        if row.current_problem_id == problem_id and row.current_shown_at is not None:
            shown = row.current_shown_at
        else:
            shown = _from_ms(shown_at) if shown_at > 0 else None
        duration = None
        if shown is not None:
            duration = int((now - shown).total_seconds() * 1000)
            duration = duration if 0 <= duration <= MAX_DURATION_MS else None
        try:
            aid = save_attempt(uid, problem, sid, row, prev, grade, gave_up, hint_viewed, response, shown,
                               duration, now)
        except IntegrityError:  # 二重送信。最初の回答の結果を見せる
            with sessions() as s:
                aid = s.execute(select(Attempt.id).where(Attempt.session_id == sid,
                                                         Attempt.problem_id == problem_id)).scalar_one()
        return redirect(f"/play/{sid}/result/{aid}")

    def save_attempt(uid: int, problem: Problem, sid: int, row: StudySession, prev: int, grade: Grade,
                     gave_up: bool, hint_viewed: int, response: str, shown: datetime | None,
                     duration: int | None, now: datetime) -> int:
        with sessions.begin() as s:
            att = Attempt(
                user_id=uid, problem_id=problem.id, session_id=sid, subject=problem.subject, unit=problem.unit,
                template=problem.template, format=problem.format, device=row.device, attempt_no=prev + 1,
                is_correct=grade.correct, gave_up=gave_up, hint_viewed=bool(hint_viewed),
                explanation_viewed=gave_up, response="" if gave_up else response.strip()[:500],
                response_display=grade.response_display[:1000], chosen_index=grade.chosen_index,
                chosen_mistake=grade.chosen_mistake, shown_at=shown, duration_ms=duration, created_at=now,
            )
            s.add(att)
            s.flush()
            return att.id

    @app.get("/play/{sid}/result/{aid}")
    def result(request: Request, sid: int, aid: int, msg: str = "") -> Response:
        with sessions() as s:
            row = load_session(s, sid)
            att = s.get(Attempt, aid)
            if att is None or att.session_id != sid:
                raise HTTPException(404, "回答が見つかりません")
            problem = att.problem
            _ = problem.passage
            ids = row.problem_ids
            remaining = len(ids) - len(answered_ids(s, sid))
        return render(request, "result.html", session=row, attempt=att, problem=problem,
                      pos=ids.index(problem.id) + 1 if problem.id in ids else 0, total=len(ids),
                      remaining=remaining, subject=get_subject(problem.subject), msg=msg)

    # --- 見返し・再挑戦・報告 -----------------------------------------------

    @app.get("/history")
    def history(request: Request, filter: str = "all", subject: str = "") -> Response:  # noqa: A002
        uid = user_id(request)
        with sessions() as s:
            q = (select(Attempt.problem_id, func.max(Attempt.id), func.count())
                 .where(Attempt.user_id == uid).group_by(Attempt.problem_id))
            rows = []
            for _pid, last_id, n in s.execute(q):
                last = s.get(Attempt, last_id)
                problem = last.problem
                if subject and problem.subject != subject:
                    continue
                if filter == "wrong" and (last.is_correct or problem.reported):
                    continue
                rows.append({"problem": problem, "last": last, "count": n})
        rows.sort(key=lambda r: r["last"].created_at, reverse=True)
        return render(request, "history.html", rows=rows[:300], filter=filter, subject=subject)

    @app.get("/problems/{pid}")
    def problem_page(request: Request, pid: int, msg: str = "", review_mode: int = Query(0, alias="review")) -> Response:
        with sessions() as s:
            problem = problem_or_404(s, pid)
            attempts = list(s.execute(select(Attempt).where(Attempt.problem_id == pid,
                                                            Attempt.user_id == user_id(request))
                                      .order_by(Attempt.id.desc())).scalars())
            # まだ解いていない問題は、正解が見えてしまうので問題検証モードでだけ見せる
            # （問題検証モードの一覧からのリンクには ?review=1 が付く。パスワードがあればログインも要る）。
            # ほかに見せてよいのは出題されない問題：不合格（同じ数値の問題がストックにある duplicate は除く）・
            # 削除・検証のテスト・報告済み。検証待ちの下書きはまもなくストックに入るので見せない
            hidden = problem.reported or (problem.status in ("rejected", "deleted", "test")
                                          and problem.reject_code != "duplicate")
            if not hidden and not attempts and not (review_mode and review_ok(request)):
                if review_mode:
                    return redirect("/review/login")
                raise HTTPException(404, "まだ解いていない問題です（正解つきの一覧は問題検証モードで見られます）")
            _ = problem.passage
        return render(request, "problem.html", problem=problem, attempts=attempts,
                      subject=get_subject(problem.subject), msg=msg)

    @app.post("/problems/{pid}/retry")
    def retry(request: Request, pid: int) -> Response:
        with sessions.begin() as s:
            problem = problem_or_404(s, pid)
            if problem.status != "ready" or problem.reported:
                return redirect(f"/problems/{pid}?msg=unavailable")
            device = "keyboard" if problem.format == "input" else request.cookies.get("device", "phone")
            row = StudySession(user_id=user_id(request), subject=problem.subject, device=device, kind="retry",
                               problem_ids_json=dumps([pid]), requested=1)
            s.add(row)
            s.flush()
            sid = row.id
        return redirect(f"/play/{sid}")

    @app.post("/problems/{pid}/report")
    def report(pid: int, note: str = Form(""), back: str = Form("")) -> Response:
        with sessions.begin() as s:
            problem = problem_or_404(s, pid)
            problem.reported = True
            problem.report_note = note.strip()[:1000]
            problem.reported_at = utcnow()
        target = back if back.startswith("/") and not back.startswith("//") else f"/problems/{pid}"
        sep = "&" if "?" in target else "?"
        return redirect(f"{target}{sep}msg=reported")

    @app.post("/problems/{pid}/unreport")
    def unreport(pid: int) -> Response:
        with sessions.begin() as s:
            problem = problem_or_404(s, pid)
            problem.reported = False
            problem.reported_at = None
        return redirect("/status#reported")

    @app.post("/api/preview")
    async def preview(request: Request) -> JSONResponse:
        """キーボード入力の読み取り結果を数式で見せる（sandbox の sympy。LLM は使わない）。"""
        try:
            body = await request.json()
            pid = int(body.get("problem_id"))
            text = str(body.get("text", ""))[:500]
        except (ValueError, TypeError, AttributeError):
            return JSONResponse({"ok": False, "error": "不正なリクエストです"}, status_code=400)
        with sessions() as s:
            problem = s.get(Problem, pid)
            if problem is None:
                return JSONResponse({"ok": False, "error": "問題が見つかりません"}, status_code=404)
            ans = problem.answer
        if not text.strip() or "kind" not in ans:
            return JSONResponse({"ok": False, "error": ""})
        try:
            res = sandbox.preview(text, ans["kind"], ans.get("var", "x"))
        except Exception:
            return JSONResponse({"ok": False, "error": "プレビューを表示できません"})
        return JSONResponse({"ok": bool(res.get("ok")), "latex": res.get("latex", ""), "error": res.get("error", "")})

    # --- 作成依頼 -----------------------------------------------------------

    @app.get("/generate")
    def generate_page(request: Request, msg: str = "", left: int = 0) -> Response:
        with sessions() as s:
            jobs = list(s.execute(select(Job).order_by(Job.id.desc()).limit(30)).scalars())
            data = picker_data(s, user_id(request))
            plans = {sub.id: runtime.model_plan(settings, s, sub) for sub in all_subjects()}
            # API 生成の設定がある科目だけ、作る画面に「API 生成」を出す
            api_plans = {sub.id: runtime.model_plan(settings, s, sub, "api") for sub in all_subjects()
                         if runtime.has_api_preset(s, sub)}
            ollama = kv_json(s, "ollama", {}) or {}
            api = api_info(s)
            low = low_sources(s)
        # 候補：Ollama にあるモデルと、API のモデル（「anthropic/…」）
        model_names = [m["name"] for m in ollama.get("models", [])] + api["models"]
        api_local = {k: runtime.local_roles(v, get_subject(k)) for k, v in api_plans.items()}
        return render(request, "generate.html", jobs=jobs, data=data, msg=msg, left=left, plans=plans, api_plans=api_plans,
                      api_local=api_local, low_sources=low,
                      model_names=model_names, max_verify=runtime.MAX_VERIFY_COUNT, api=api,
                      presets=runtime.PRESETS)

    def no_subunit_message(sub: Subject, scope: str, fmt: str, levels: str) -> str:
        """作れる小単元がないときの説明。選んだ範囲の小単元ごとに、使える形式とレベルを並べる。

        例：「スペル：キーボード入力・高校基礎の小単元です（選んだのは 選択式）」"""
        smap = sub.subunit_map()
        wanted = [lv for lv in levels.split(",") if lv]
        lines = []
        for tid in sub.templates_for(scope):
            unit, su = smap[tid]
            reasons = []
            if fmt not in su.formats:
                reasons.append(f"形式は{'・'.join(FORMATS[f] for f in su.formats)}だけ（選んだのは{FORMATS.get(fmt, fmt)}）")
            if wanted and su.level not in wanted:
                reasons.append(f"レベルは{LEVELS.get(su.level, su.level)}（選んだのは{'・'.join(LEVELS.get(w, w) for w in wanted)}）")
            if reasons:
                lines.append(f"{unit.label}／{su.label}：" + "、".join(reasons))
        return ("この範囲・形式・レベルに当てはまる小単元がありません。" + ("\n" + "\n".join(lines[:12]) if lines else ""))

    @app.post("/generate")
    async def generate(request: Request) -> Response:
        form = await request.form()
        subject = str(form.get("subject", ""))
        sub = subject_or_404(subject)
        scope_s = form_scope(sub, [str(v) for v in form.getlist("scope")])
        levels_s = form_levels([str(v) for v in form.getlist("levels")])
        fmt = str(form.get("format", "choice"))
        if fmt not in sub.formats or not sub.scope_valid(scope_s):
            raise HTTPException(400, "選び方が正しくありません")
        if not sub.templates_for(scope_s, fmt, levels_s):
            raise HTTPException(400, no_subunit_message(sub, scope_s, fmt, levels_s))

        def field(name: str) -> str:
            """その科目の欄（m_<科目>_<名前>）。前の版の画面の欄の名前（頭なし）も読む。打ち込んだ名前を優先する"""
            for key in (f"m_{sub.id}_{name}_text", f"{name}_text", f"m_{sub.id}_{name}", name):
                value = str(form.get(key, "")).strip()
                if value:
                    return value[:128]
            return ""

        # 作り方：ローカル生成・API 生成は「状態」のその科目の設定のまま（モデルの欄は読まない）。
        # 手動（前の版の画面のように作り方の欄がないときも）は、モデルの欄で選んだもの
        preset = field("mode") or "manual"
        if preset not in runtime.PRESETS:
            raise HTTPException(400, "選び方が正しくありません")
        with sessions.begin() as s:
            # 依頼ごとにモデルを記録する（空の欄は「状態」のその科目の設定）。後で設定を変えても、この依頼はこのモデルで最後まで処理する
            plan = runtime.model_plan(settings, s, sub)
            if preset == "api" and not runtime.has_api_preset(s, sub):
                raise HTTPException(400, f"{sub.name}の API 生成の設定がありません（状態 → モデルと思考モード）")
            if preset != "manual":
                chosen = runtime.model_plan(settings, s, sub, preset)
            else:
                review_shown = field("review_shown")
                v2 = field("verify_model_2")
                gen_model = field("gen_model") or plan.gen_model
                # 科目だけの役割：欄で選んだモデル → 科目の設定 → この依頼の作成役（「作成役と同じ」）
                extra = {role: field(f"role_{role}") or dict(plan.extra).get(role) or gen_model
                         for role in sub.model_roles}
                verify_model = field("verify_model") or plan.verify_model
                review_model = field("review_model") or plan.review_model
                chosen = runtime.ModelPlan(
                    gen_model=gen_model,
                    verify_model=verify_model,
                    verify_count=max(1, min(runtime.MAX_VERIFY_COUNT, _int(field("verify_count"), plan.verify_count))),
                    verify_model_2="" if v2 == "-" else (v2 or plan.verify_model_2),
                    # チェックを外すと送られないので、欄を出したこと（review_shown）で見分ける
                    review=(field("review") == "on") if review_shown else plan.review,
                    review_model="" if review_model == verify_model else review_model,
                    extra=tuple(sorted((r, m) for r, m in extra.items() if m)),
                )
            count = max(1, min(MAX_JOB, _int(str(form.get("count", "10")), 10)))
            templates = sub.templates_for(scope_s, fmt, levels_s)
            # 数え方「小単元ごとに」：選んだ範囲の小単元 1 つにつき 1 件の依頼に分ける（それぞれこの問題数。始まって
            # いない分だけ取り消して次の日に回せる。同じ科目の依頼は続けて処理される）
            split = str(form.get("split", "")) == "subunit" and len(templates) > 1
            scopes = [f"tmpl:{t}" for t in templates] if split else [scope_s]
            for one in scopes:
                # 検証のやり方も依頼したときの設定で（API 生成は API 生成だけの値があればそれ）
                job = Job(subject=sub.id, scope=one, levels=levels_s, format=fmt, count=count,
                          options_json=json.dumps(runtime.verify_options(s, sub, "api" if preset == "api" else "local")))
                runtime.apply_plan(job, chosen)
                runtime.record_think(settings, s, job, chosen)  # 思考モードも依頼したときの設定で最後まで
                s.add(job)
            left = remaining_for(s, sub, templates, fmt)
        if split:
            return redirect(f"/generate?msg=queued_split&left={len(scopes)}")
        if left is not None and left < job.count:  # 題材・語の残りが頼んだ数より少ない（第 11 回のレビュー 2-3）
            return redirect(f"/generate?msg=queued_low&left={left}")
        return redirect("/generate?msg=queued")

    def remaining_for(s: Session, sub: Subject, templates: list[str], fmt: str) -> int | None:
        """選んだ範囲でまだ作れる問題の数の目安（科目が数えないなら None）。"""
        total, counted = 0, False
        for t in templates:
            existing = set(s.execute(select(Problem.params_key).where(
                Problem.template == t, Problem.status.in_(("ready", "draft", "test")))).scalars())
            topics = set(s.execute(select(Passage.topic).where(Passage.template == t,
                                                               Passage.status != "rejected")).scalars())
            n = sub.remaining(t, fmt, existing, topics, data=runtime.subject_data(s, sub.id))
            if n is not None:
                total, counted = total + n, True
        return total if counted else None

    @app.post("/jobs/{job_id}/cancel")
    def cancel(job_id: int, back: str = Form("/generate")) -> Response:
        with sessions.begin() as s:
            job = s.get(Job, job_id)
            if job and job.status in ("pending", "waiting"):  # まだ始まっていない（止まっている）依頼はすぐ取り消し済み
                job.status, job.progress, job.error, job.finished_at = "cancelled", "", "取り消しました", utcnow()
            elif job and job.status == "running":
                # 処理中の依頼は worker が数秒以内に止める（Ollama への問い合わせも途中で切る）
                job.status, job.progress = "cancelling", "取り消し中（worker が止まるのを待っています）"
        return redirect(back if back.startswith("/") and not back.startswith("//") else "/generate")

    @app.get("/jobs.json")
    def jobs_json() -> dict[str, Any]:
        with sessions() as s:
            jobs = s.execute(select(Job).where(Job.status.in_(("pending", "running", "waiting", "cancelling"))))\
                .scalars()
            return {"jobs": [{"id": j.id, "status": j.status, "progress": j.progress, "made": j.made,
                              "count": j.count} for j in jobs]}

    # --- 状態 ---------------------------------------------------------------

    def status_data(s: Session, uid: int) -> dict[str, Any]:
        worker = kv_json(s, "worker", {}) or {}
        worker_at = kv_updated_at(s, "worker")
        ollama = kv_json(s, "ollama", {}) or {}
        last_backup = backup.latest_time(settings.backup_dir)
        return {
            "worker": worker,
            # LLM の 1 回の呼び出しは最大 LLM_TIMEOUT 秒かかるので、処理中はその分だけ待つ
            "worker_alive": bool(worker_at and utcnow() - worker_at < timedelta(
                seconds=180 + (settings.llm_timeout if worker.get("job_id") else 0))),
            "worker_at": worker_at,
            "ollama": ollama,
            "stock": stock.stock_summary(s, uid, settings.low_stock),
            "jobs_open": s.execute(select(func.count()).select_from(Job)
                                   .where(Job.status.in_(("pending", "running", "waiting", "cancelling"))))
            .scalar_one(),
            "backup_last": localtime(last_backup, "%Y/%m/%d %H:%M") if last_backup else None,
            "backup_count": len(backup.list_backups(settings.backup_dir)),
            "backup_info": kv_json(s, "backup", {}) or {},
            "source_check": kv_json(s, "source_check", {}) or {},
            "source_check_days": settings.source_check_days,
            "api": api_info(s),
            "low_sources": low_sources(s),
        }

    STATUS_PAGES = {"/status": "まとめ", "/status/models": "モデルと思考モード", "/status/quality": "検証の成績",
                    "/status/llm": "LLM の呼び出し", "/review": "問題検証モード"}
    templates.env.globals["STATUS_PAGES"] = STATUS_PAGES

    @app.get("/status")
    def status(request: Request, msg: str = "") -> Response:
        uid = user_id(request)
        with sessions() as s:
            data = status_data(s, uid)
            plan = runtime.model_plan(settings, s)
            jobs = list(s.execute(select(Job).order_by(Job.id.desc()).limit(15)).scalars())
            per_template = stock.per_template_rejects(s)
            templ = stock.template_stock(s, uid)
            reported = list(s.execute(select(Problem).where(Problem.reported.is_(True))
                                      .order_by(Problem.reported_at.desc())).scalars())
        return render(request, "status.html", page="/status", **data, plan=plan, jobs=jobs,
                      per_template=per_template, templ=templ, reported=reported, sandbox_ok=sandbox.healthy(),
                      settings=settings, msg=msg)

    @app.get("/status/models")
    def status_models(request: Request, msg: str = "") -> Response:
        with sessions() as s:
            plan = runtime.model_plan(settings, s)
            overrides = runtime.overrides(s)
            subject_settings = runtime.subject_settings(s)
            plans = {sub.id: runtime.model_plan(settings, s, sub) for sub in all_subjects()}
            api_plans = {sub.id: runtime.model_plan(settings, s, sub, "api") for sub in all_subjects()}
            has_api = {sub.id: runtime.has_api_preset(s, sub) for sub in all_subjects()}
            api_local = {sub.id: runtime.local_roles(api_plans[sub.id], sub) for sub in all_subjects()}
            options_now = {sub.id: runtime.verify_options(s, sub) for sub in all_subjects()}
            today = runtime.api_daily(s).get(runtime.day_key(settings), {})
            think_choices = runtime.think_settings(s)
            ollama = kv_json(s, "ollama", {}) or {}
            tests = list(s.execute(select(Job).where(Job.is_test.is_(True)).order_by(Job.id.desc()).limit(5))
                         .scalars())
            api = api_info(s)
        ollama_names = [m["name"] for m in ollama.get("models", [])]
        model_names = ollama_names + api["models"]
        # 思考モードの一覧は、Ollama に今あるモデルだけ（保存した設定は消さないので、入れ直せば同じ設定が効く）
        think_rows = []
        for name in ollama_names:
            effective = runtime.resolve_think(name, think_choices, settings.think)
            by_subject = [f"{sub.name}の依頼では{runtime.THINK_CHOICES[sub.default_think[name]]}"
                          for sub in all_subjects() if name in sub.default_think and name not in think_choices]
            think_rows.append({"model": name, "choice": "on" if effective else "off",
                               "saved": name in think_choices, "subject_note": "・".join(by_subject)})
        return render(request, "status_models.html", page="/status/models", plan=plan, overrides=overrides,
                      think_rows=think_rows, think_labels=runtime.THINK_CHOICES, model_names=model_names,
                      subject_settings=subject_settings, plans=plans, api_plans=api_plans, has_api=has_api, today=today,
                      api_local=api_local, options_now=options_now,
                      roles=runtime.ROLES, api_prefix=runtime.API_PREFIX,
                      daily_keys=runtime.DAILY_KEYS,
                      ollama=ollama, tests=tests, settings=settings, max_verify=runtime.MAX_VERIFY_COUNT, msg=msg,
                      api=api)

    @app.post("/status/api")
    def save_api(monthly: str = Form(""), per_job: str = Form("")) -> Response:
        """API の利用額の上限（ドル）。空の欄は変えない。"""
        with sessions.begin() as s:
            runtime.save_api_limits(s, monthly.strip(), per_job.strip())
        return redirect("/status/models?msg=api#api")

    @app.get("/status/quality")
    def status_quality(request: Request, days: str = "30", from_job: str = "") -> Response:
        days_n, from_n = max(0, _int(days, 30)), max(0, _int(from_job, 0))
        with sessions() as s:
            stats = stock.verify_stats(s, days_n, from_n)
            job_rows = stock.job_stats(s, days_n, from_n)
            rejected = stock.recent_rejected(s, days_n, from_n)
        codes = {}
        for sub in all_subjects():
            codes.update(sub.all_reject_codes())
        return render(request, "status_quality.html", page="/status/quality", stats=stats, job_rows=job_rows,
                      rejected=rejected, codes=codes, days=days_n, from_job=from_n or "")

    @app.get("/status/quality/export.md")
    def status_quality_export(days: str = "30", from_job: str = "", download: int = 0) -> Response:
        """「検証の成績」を Markdown で書き出す（第 5 回のレビュー E-1）。"""
        days_n, from_n = max(0, _int(days, 30)), max(0, _int(from_job, 0))
        with sessions() as s:
            stats = stock.verify_stats(s, days_n, from_n)
            job_rows = stock.job_stats(s, days_n, from_n)
            # 書き出しは 300 件まで（画面は新しい 30 件。第 16〜18 回のレビュー：依頼を絞っても古い不合格が見えなかった）
            rejected = stock.recent_rejected(s, days_n, from_n, limit=300)
        codes = {}
        for sub in all_subjects():
            codes.update(sub.all_reject_codes())
        period = {1: "直近 24 時間", 7: "7 日", 30: "30 日", 0: "すべて"}.get(days_n, f"{days_n} 日")
        if from_n:
            period += f"・依頼 #{from_n} 以降"
        text = review.quality_markdown(stats, job_rows, rejected, codes, period, when=lambda dt: localtime(dt))
        headers = {"Content-Disposition": 'attachment; filename="quality.md"'} if download else {}
        return PlainTextResponse(text, media_type="text/markdown; charset=utf-8", headers=headers)

    @app.get("/review/rereview.md")
    def review_rereview_table(request: Request, subject: str = "", unit: str = "", level: str = "",
                              gen_model: str = "", status: str = "ready", date_from: str = "", date_to: str = "",
                              id_from: str = "", id_to: str = "", download: int = 0) -> Response:
        """見直しのやり直しの比較表（問題 × 見直し役）。絞り込みは問題検証モードと同じ（E-2）。"""
        if not review_ok(request):
            return redirect("/review/login")
        f = review_filters(subject, unit, level, gen_model, status, date_from, date_to, id_from, id_to)
        with sessions() as s:
            rows = review.query(s, **review_query_args(f), limit=500)
            text = review.rereview_table(rows)
        headers = {"Content-Disposition": 'attachment; filename="rereview.md"'} if download else {}
        return PlainTextResponse(text, media_type="text/markdown; charset=utf-8", headers=headers)

    @app.get("/status/llm")
    def status_llm(request: Request) -> Response:
        with sessions() as s:
            llm_calls = list(reversed(kv_json(s, "llm_calls", []) or []))
        return render(request, "status_llm.html", page="/status/llm", llm_calls=llm_calls)

    @app.get("/status.json")
    def status_json(request: Request) -> dict[str, Any]:
        with sessions() as s:
            data = status_data(s, user_id(request))
            data["verify"] = stock.verify_stats(s)
            data["models"] = runtime.model_plan(settings, s).__dict__
        data["worker_at"] = data["worker_at"].isoformat() if data["worker_at"] else None
        data["sandbox_ok"] = sandbox.healthy()
        return json.loads(json.dumps(data, default=str))

    @app.post("/status/models")
    def save_models(gen_model: str = Form(""), verify_model: str = Form(""), verify_count: str = Form(""),
                    verify_model_2: str = Form(""), review: str = Form("on"), review_model: str = Form("")) -> Response:
        with sessions.begin() as s:
            runtime.save_overrides(s, {"gen_model": gen_model, "verify_model": verify_model,
                                       "verify_count": verify_count, "verify_model_2": verify_model_2,
                                       "review": "off" if review == "off" else "on", "review_model": review_model})
        return redirect("/status/models?msg=saved#models")

    @app.post("/status/subject-models")
    async def save_subject_models(request: Request) -> Response:
        """科目ごとの上書き（役割ごとのモデルと API の 1 日の上限）。空の欄は全体の設定。「既定値に戻す」で全部消す。"""
        form = await request.form()
        sub = subject_or_404(str(form.get("subject", "")))
        roles = [*runtime.ROLES, *sub.model_roles]
        keys = [*roles, *(runtime.API_PREFIX + r for r in roles), *runtime.DAILY_KEYS,
                *(f"opt_{k}" for k in sub.verify_options),
                *(f"{runtime.API_PREFIX}opt_{k}" for k, spec in sub.verify_options.items() if spec.get("api"))]
        values = {} if form.get("action") == "reset" else {k: str(form.get(k, "")) for k in keys}
        with sessions.begin() as s:
            runtime.save_subject_settings(s, sub.id, values)
        return redirect(f"/status/models?msg=subject#subject-{sub.id}")

    @app.post("/status/think")
    def save_think(model: str = Form(...), choice: str = Form("off")) -> Response:
        if choice not in runtime.THINK_CHOICES:
            raise HTTPException(400, "選び方が正しくありません")
        with sessions.begin() as s:
            runtime.save_think_setting(s, model.strip(), choice)
        return redirect("/status/models?msg=think#think")

    @app.post("/status/test")
    def verify_test(target: str = Form("")) -> Response:
        """検証のテスト：わざと正解をずらした問題を 1 問流す（ストックには入らない）。

        target は "<科目ID>" か "<科目ID>|<小単元ID>"。テストに対応する科目（test_format あり）だけ。
        """
        subject_id, _, template = target.partition("|")
        sub = get_subject(subject_id)
        scope = f"tmpl:{template}" if template else ""
        if sub is None or not sub.test_format or not sub.scope_valid(scope):
            raise HTTPException(400, "選び方が正しくありません")
        with sessions.begin() as s:
            job = Job(subject=sub.id, scope=scope, format=sub.test_format, count=1, is_test=True,
                      options_json=json.dumps(runtime.verify_options(s, sub)))
            plan = runtime.model_plan(settings, s, sub)
            runtime.apply_plan(job, plan)
            runtime.record_think(settings, s, job, plan)
            s.add(job)
        return redirect("/status/models?msg=test#tests")

    # --- 問題検証モード（親向け） ---------------------------------------------

    def review_filters(subject: str, unit: str, level: str, gen_model: str, status: str,
                       date_from: str = "", date_to: str = "", id_from: str = "", id_to: str = "") -> dict[str, str]:
        return {"subject": subject, "unit": unit, "level": level, "gen_model": gen_model,
                "status": status if status in review.STATUSES else "ready",
                "date_from": _date_text(date_from), "date_to": _date_text(date_to),
                "id_from": str(max(0, _int(id_from, 0)) or ""), "id_to": str(max(0, _int(id_to, 0)) or "")}

    def review_query_args(f: dict[str, str]) -> dict[str, Any]:
        """画面の絞り込み（日付は日本時間の日）を review.query の引数に。"""
        def utc(day: str, plus: int = 0) -> datetime | None:
            if not day:
                return None
            local = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=tz) + timedelta(days=plus)
            return local.astimezone(timezone.utc).replace(tzinfo=None)

        return {"subject": f["subject"], "unit": f["unit"], "level": f["level"], "gen_model": f["gen_model"],
                "status": f["status"], "since": utc(f["date_from"]), "until": utc(f["date_to"], 1),
                "id_from": _int(f["id_from"], 0), "id_to": _int(f["id_to"], 0)}

    @app.get("/review")
    def review_page(request: Request, subject: str = "", unit: str = "", level: str = "", gen_model: str = "",
                    status: str = "ready", date_from: str = "", date_to: str = "", id_from: str = "",
                    id_to: str = "", page: int = 1, msg: str = "", n: int = 0, detail: str = "") -> Response:
        if not review_ok(request):
            return redirect("/review/login")
        f = review_filters(subject, unit, level, gen_model, status, date_from, date_to, id_from, id_to)
        per = 50
        page = max(1, page)
        with sessions() as s:
            rows = review.query(s, **review_query_args(f), limit=per + 1, offset=(page - 1) * per)
            for p in rows:
                _ = p.passage, p.job
            options = review.filter_options(s)
            ollama = kv_json(s, "ollama", {}) or {}
            model_names = [m["name"] for m in ollama.get("models", [])] + api_info(s)["models"]
            reviewer = runtime.model_plan(settings, s, get_subject(subject)).reviewer
            goldens = [gs for gs in (golden.golden_set(s, sub.id) for sub in all_subjects()) if gs is not None]
            option_now = {sub.id: runtime.verify_options(s, sub) for sub in all_subjects()}
            source_subjects = []  # 資料の一覧を書き出せる科目（公共）と、小単元ごとの残り
            for sub in all_subjects():
                rep = sources_report(s, sub)
                if rep is not None:
                    source_subjects.append({"id": sub.id, "name": sub.name, "warn": sub.remaining_warn,
                                            "templates": rep["templates"], "changed": len(rep["changed_problems"]),
                                            "note": rep["data"].get("note", ""),
                                            "updated_at": rep["data"].get("updated_at", "")})
        return render(request, "review.html", goldens=goldens, source_subjects=source_subjects, detail=detail[:1000], option_values=lambda k: option_now.get(k, {}),
                      subject_options=lambda k: getattr(get_subject(k), "verify_options", {}), subject_name=lambda k: getattr(get_subject(k), "name", k), page="/review", problems=rows[:per], more=len(rows) > per,
                      page_no=page, f=f, options=options, labels=review.labels, mistake=review.mistake_label,
                      issues=review.text_issues, think=review.think_text, locked=bool(settings.review_password),
                      msg=msg, n=n, model_names=model_names, reviewer=reviewer, rereviews=review.rereviews,
                      verify_runs=review.verify_runs,
                      max_rereview=review.MAX_REREVIEW)

    @app.post("/review/golden")
    async def review_golden(request: Request, subject: str = Form(...), verify_model: str = Form(""),
                            verify_text: str = Form(""), verify_count: str = Form("2"), review_model: str = Form(""),
                            review_text: str = Form(""), with_review: str = Form(""),
                            with_passage: str = Form(""), fast: str = Form("")) -> Response:
        """見本集での測定（第 6 回のレビューの 5 章）：見本集の問題に、選んだ検証役・見直し役で検証・見直しをかける。
        結果は依頼に残すだけ（ストック・問題の記録は変えない）。"""
        if not review_ok(request):
            return redirect("/review/login")
        form = await request.form()
        verifier = (verify_text.strip() or verify_model.strip())[:128]
        reviewer_ = (review_text.strip() or review_model.strip())[:128]
        if not verifier:
            raise HTTPException(400, "検証役のモデルを選んでください")
        with sessions.begin() as s:
            gs = golden.golden_set(s, subject)
            if gs is None or not gs.samples:
                raise HTTPException(404, "この科目の見本集がありません")
            count = max(1, min(runtime.MAX_VERIFY_COUNT, _int(verify_count, 2)))
            plan = runtime.ModelPlan(gen_model=verifier, verify_model=verifier, verify_count=count, verify_model_2="",
                                     review=with_review == "on", review_model=reviewer_)
            job = Job(subject=subject, scope="", format="", count=len(gs.samples), kind="golden",
                      target_ids_json=json.dumps([x.id for x in gs.samples]), review_passage=with_passage == "on")
            # 検証のやり方：画面で選んだもの（科目の verify_options の欄 opt_<キー> をすべて読む）。選んでいないものは
            # 科目の設定。前の版は 3 つの欄しか読まず、1 対 1 の判定・食い違うときなどは画面で選んでも無視していた
            opts = runtime.verify_options(s, get_subject(subject))
            specs = getattr(get_subject(subject), "verify_options", {})
            for k, spec in specs.items():
                v = form.get(f"opt_{k}")
                if isinstance(v, str) and v in spec["choices"]:
                    opts[k] = v
            if fast == "on":  # 検証で弾いた問題の見直しを省く（速い。結果の「弾いた」は変わらない）
                opts["golden_fast"] = "on"
            job.options_json = json.dumps(opts)
            runtime.apply_plan(job, plan)
            runtime.record_think(settings, s, job, plan)
            s.add(job)
        return redirect(f"/review?msg=golden&n={len(gs.samples)}")

    @app.get("/review/golden.md")
    def review_golden_table(request: Request, subject: str = "english", download: int = 0) -> Response:
        """見本集の測定の比べる表（問題 × 構成 → 弾いた／通した／要確認）。"""
        if not review_ok(request):
            return redirect("/review/login")
        with sessions() as s:
            gs = golden.golden_set(s, subject)
            if gs is None:
                raise HTTPException(404, "この科目の見本集がありません")
            jobs = list(s.execute(select(Job).where(Job.kind == "golden", Job.subject == subject,
                                                    Job.made > 0).order_by(Job.id)).scalars())
            text = golden.to_markdown(gs, jobs, golden.past_reviews(s, [x.id for x in gs.samples]))
        headers = {"Content-Disposition": f'attachment; filename="golden_{subject}.md"'} if download else {}
        return PlainTextResponse(text, media_type="text/markdown; charset=utf-8", headers=headers)

    # --- 資料の一覧（公共。2026-11-22）：書き出し → クラウドの AI で確かめる → 取り込む ---------------

    def sources_inputs(s: Session, sub: Subject) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        passages = [{"id": p.id, "template": p.template, "topic": p.topic, "status": p.status, "title": p.title,
                     "source_title": p.source_title, "source_url": p.source_url, "source_info": p.source_info}
                    for p in s.execute(select(Passage).where(Passage.subject == sub.id).order_by(Passage.id)).scalars()]
        problems = [{"id": i, "passage_id": pid, "template": t, "status": st, "question": q}
                    for i, pid, t, st, q in s.execute(
                        select(Problem.id, Problem.passage_id, Problem.template, Problem.status, Problem.question)
                        .where(Problem.subject == sub.id, Problem.passage_id.is_not(None), Problem.status != "test"))]
        return passages, problems

    def sources_report(s: Session, sub: Subject) -> dict[str, Any] | None:
        passages, problems = sources_inputs(s, sub)
        return sub.sources_report(runtime.subject_data(s, sub.id), passages, problems)

    def low_sources(s: Session) -> list[dict[str, Any]]:
        """あと作れる問題が少ない小単元（Subject.remaining_warn を下回るもの）と、資料が変わった本文の数。"""
        out = []
        for sub in all_subjects():
            if not sub.remaining_warn:
                continue
            data = runtime.subject_data(s, sub.id)
            for unit in sub.units():
                for su in unit.subunits:
                    # 作成と同じ数え方：鮮度の調査で変わった本文の資料は、取り直せるので使っていないものに数える
                    topics = {p.topic for p in s.execute(select(Passage).where(Passage.template == su.id,
                                                                               Passage.status != "rejected")).scalars()
                              if (p.source_info or {}).get("check") != "changed"}
                    n = sub.remaining(su.id, "", set(), topics, data=data)
                    if n is not None and n < sub.remaining_warn:
                        out.append({"subject": sub.name, "subject_id": sub.id, "label": su.label, "remaining": n})
        return out

    def changed_sources(s: Session) -> int:
        n = 0
        for p in s.execute(select(Passage).where(Passage.source_info_json.like('%"check"%'))).scalars():
            if (p.source_info or {}).get("check") in ("changed", "missing"):
                n += 1
        return n

    @app.get("/review/sources.json")
    def review_sources_json(request: Request, subject: str = "") -> Response:
        if not review_ok(request):
            return redirect("/review/login")
        sub = subject_or_404(subject)
        with sessions() as s:
            rep = sources_report(s, sub)
        if rep is None:
            raise HTTPException(404, "この科目には資料の一覧がありません")
        return Response(json.dumps(rep, ensure_ascii=False, indent=1), media_type="application/json; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="sources_{subject}.json"'})

    @app.get("/review/sources.md")
    def review_sources_md(request: Request, subject: str = "", download: int = 0) -> Response:
        if not review_ok(request):
            return redirect("/review/login")
        sub = subject_or_404(subject)
        with sessions() as s:
            rep = sources_report(s, sub)
        if rep is None:
            raise HTTPException(404, "この科目には資料の一覧がありません")
        headers = {"Content-Disposition": f'attachment; filename="sources_{subject}.md"'} if download else {}
        return PlainTextResponse(sub.sources_markdown(rep), media_type="text/markdown; charset=utf-8", headers=headers)

    @app.post("/review/sources")
    async def review_sources_import(request: Request) -> Response:
        """取り込み用の JSON（ファイルか、貼り付けた文字）を確かめて取り込む。前の値は「元に戻す」で戻せる。"""
        if not review_ok(request):
            return redirect("/review/login")
        form = await request.form()
        sub = subject_or_404(str(form.get("subject", "")))
        upload = form.get("file")
        text = str(form.get("text", "") or "")
        if upload is not None and hasattr(upload, "read"):
            raw = await upload.read()
            if raw:
                text = raw.decode("utf-8-sig", errors="replace")
        try:
            payload = json.loads(text)
        except ValueError as exc:
            return redirect(f"/review?msg=sources_error&detail={quote_url('JSON を読めません：' + str(exc)[:200])}#sources")
        with sessions.begin() as s:
            try:
                new, delete, notes = sub.apply_sources(runtime.subject_data(s, sub.id), payload)
            except (ValueError, TypeError, AttributeError) as exc:  # 形の崩れた JSON（500 にしない。締めのレビュー 軽微-5）
                return redirect(f"/review?msg=sources_error&detail={quote_url(str(exc)[:500])}#sources")
            runtime.save_subject_data(s, sub.id, new)
            deleted = []
            for pid in dict.fromkeys(delete):
                p = s.get(Problem, pid)
                if p is not None and p.subject == sub.id and p.status == "ready":
                    p.status = "deleted"
                    p.verification_json = dumps(p.verification + [
                        {"step": "資料の確かめで削除", "ok": False, "at": utcnow().isoformat(),
                         "summary": "資料の一覧の取り込みで削除した（" + (str(new.get("note") or "")[:120] or "メモなし") + "）"}])
                    deleted.append(pid)
        notes.append(f"削除した問題 {len(deleted)} 問" + (f"（{', '.join(map(str, deleted[:20]))}）" if deleted else ""))
        return redirect(f"/review?msg=sources_done&detail={quote_url('／'.join(notes))}#sources")

    @app.post("/review/sources/undo")
    async def review_sources_undo(request: Request) -> Response:
        if not review_ok(request):
            return redirect("/review/login")
        form = await request.form()
        sub = subject_or_404(str(form.get("subject", "")))
        with sessions.begin() as s:
            ok = runtime.restore_subject_data(s, sub.id)
        detail = "資料の一覧を 1 つ前の取り込みに戻しました（削除した問題は戻りません。必要なら「ストックに戻す」で）" if ok \
            else "戻せる前の取り込みがありません"
        return redirect(f"/review?msg=sources_done&detail={quote_url(detail)}#sources")

    @app.get("/review/golden.json")
    def review_golden_json(request: Request, subject: str = "english") -> Response:
        """データベースから加えた問題も items に入れた見本集（docs/reviews のファイルを差し替えるとき用）。"""
        if not review_ok(request):
            return redirect("/review/login")
        with sessions() as s:
            gs = golden.golden_set(s, subject)
            if gs is None:
                raise HTTPException(404, "この科目の見本集がありません")
            text = golden.export_json(gs)
        return Response(text, media_type="application/json; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="golden_set_{subject}.json"'})

    @app.post("/review/rereview")
    def review_rereview(request: Request, subject: str = Form(""), unit: str = Form(""), level: str = Form(""),
                        gen_model: str = Form(""), status: str = Form("ready"), date_from: str = Form(""),
                        date_to: str = Form(""), id_from: str = Form(""), id_to: str = Form(""),
                        model: str = Form(""), model_text: str = Form(""), limit: str = Form("20"),
                        with_passage: str = Form("")) -> Response:
        """見直しだけをやり直す依頼：絞り込んだ問題（新しい順に limit 問まで）を、選んだモデルで見直す。

        結果は各問題の記録に足すだけで、合否は変えない（見直し役のモデルを比べる・前に作った問題を点検し直すため）。
        """
        if not review_ok(request):
            return redirect("/review/login")
        f = review_filters(subject, unit, level, gen_model, status, date_from, date_to, id_from, id_to)
        count = max(1, min(review.MAX_REREVIEW, _int(limit, 20)))
        chosen = (model_text.strip() or model.strip())[:128]
        if not chosen:
            raise HTTPException(400, "見直しに使うモデルを選んでください")
        with sessions.begin() as s:
            rows = review.query(s, **review_query_args(f), limit=count)
            if not rows:
                return redirect("/review?msg=rereview_empty")
            subjects_ = [p.subject for p in rows]
            main = max(set(subjects_), key=subjects_.count)  # 依頼の一覧に出す科目（いちばん多いもの）
            plan = runtime.ModelPlan(gen_model=chosen, verify_model=chosen, verify_count=1, verify_model_2="",
                                     review=True, review_model="")
            job = Job(subject=main, scope="", format="", count=len(rows), kind="review",
                      target_ids_json=json.dumps([p.id for p in rows]), review_passage=with_passage == "on")
            runtime.apply_plan(job, plan)
            runtime.record_think(settings, s, job, plan)
            s.add(job)
        return redirect(f"/review?msg=rereview&n={len(rows)}")

    @app.get("/review/export.md")
    def review_export(request: Request, subject: str = "", unit: str = "", level: str = "", gen_model: str = "",
                      status: str = "ready", date_from: str = "", date_to: str = "", id_from: str = "",
                      id_to: str = "", download: int = 0) -> Response:
        if not review_ok(request):
            return redirect("/review/login")
        f = review_filters(subject, unit, level, gen_model, status, date_from, date_to, id_from, id_to)
        with sessions() as s:
            rows = review.query(s, **review_query_args(f), limit=500)
            for p in rows:
                _ = p.passage, p.job
            shown = {"科目": get_subject(subject).name if get_subject(subject) else "",
                     "単元": next((u.label for sub in all_subjects() for u in sub.units() if u.id == unit), unit),
                     "レベル": LEVELS.get(level, ""), "作成役": gen_model,
                     "状態": review.STATUSES[f["status"]] if f["status"] != "ready" else "",
                     "作成日": "〜".join([f["date_from"], f["date_to"]]) if f["date_from"] or f["date_to"] else "",
                     "管理番号": f"#{f['id_from'] or '?'}〜#{f['id_to'] or '?'}" if f["id_from"] or f["id_to"] else ""}
            text = review.to_markdown(rows, shown, lambda dt: localtime(dt, "%Y/%m/%d %H:%M"))
        headers = {"Content-Disposition": 'attachment; filename="problems.md"'} if download else {}
        return PlainTextResponse(text, media_type="text/markdown; charset=utf-8", headers=headers)

    @app.post("/review/normalize")
    def review_normalize(request: Request) -> Response:
        """前に作った問題の表記をまとめて直す（作成のときと同じ機械的な直し。LLM は使わない）。"""
        if not review_ok(request):
            return redirect("/review/login")
        with sessions.begin() as s:
            n = review.normalize_all(s)
        return redirect(f"/review?status=issues&msg=normalized&n={n}")

    @app.post("/review/delete-ids")
    def review_delete_ids(request: Request, ids: str = Form("")) -> Response:
        if not review_ok(request):
            return redirect("/review/login")
        with sessions.begin() as s:
            done = review.delete_ids(s, ids)
        return redirect(f"/review?msg=deleted_ids&n={len(done)}")

    @app.post("/review/delete-issues")
    def review_delete_issues(request: Request) -> Response:
        """表記の点検で引っかかるストックの問題をまとめて削除する（作り直しは「作る」から依頼する）。"""
        if not review_ok(request):
            return redirect("/review/login")
        with sessions.begin() as s:
            hits = review.query(s, status="issues", limit=100000)
            for p in hits:
                p.status = "deleted"
        return redirect(f"/review?msg=deleted_ids&n={len(hits)}")

    @app.post("/review/{pid}/delete")
    def review_delete(request: Request, pid: int, back: str = Form("/review")) -> Response:
        """削除は status を deleted にするだけ（出題しない。回答の記録は残す）。"""
        if not review_ok(request):
            return redirect("/review/login")
        with sessions.begin() as s:
            problem = problem_or_404(s, pid)
            if problem.status == "ready":
                problem.status = "deleted"
        target = back if back.startswith("/review") else "/review"
        return redirect(target + ("&" if "?" in target else "?") + "msg=deleted")

    @app.post("/review/{pid}/restore")
    def review_restore(request: Request, pid: int, back: str = Form("/review")) -> Response:
        if not review_ok(request):
            return redirect("/review/login")
        with sessions.begin() as s:
            problem = problem_or_404(s, pid)
            if problem.status == "deleted":
                problem.status = "ready"
            elif problem.status == "rejected" and problem.reject_code == "needs_check":
                # 要確認（検証の判定が割れた）を開発者が確かめてストックに入れる。記録に残す
                problem.status, problem.reject_code = "ready", ""
                problem.verification_json = dumps(problem.verification + [
                    {"step": "要確認からストックへ", "ok": True, "summary": "問題検証モードで確かめてストックに入れた",
                     "at": utcnow().isoformat()}])
        target = back if back.startswith("/review") else "/review"
        return redirect(target + ("&" if "?" in target else "?") + "msg=restored")

    @app.post("/review/{pid}/discard")
    def review_discard(request: Request, pid: int, back: str = Form("/review"), note: str = Form("")) -> Response:
        """要確認（検証の判定が割れた）を確かめて捨てる。不合格のまま、理由を「要確認を確かめて捨てた」にする。"""
        if not review_ok(request):
            return redirect("/review/login")
        with sessions.begin() as s:
            problem = problem_or_404(s, pid)
            if problem.status == "rejected" and problem.reject_code == "needs_check":
                problem.reject_code = "checked_rejected"
                problem.reject_reason = (note.strip()[:300] or "問題検証モードで確かめて捨てた") + "（" + \
                    problem.reject_reason[:200] + "）"
                problem.verification_json = dumps(problem.verification + [
                    {"step": "要確認から不合格へ", "ok": False, "summary": note.strip()[:300] or "問題検証モードで確かめて捨てた",
                     "at": utcnow().isoformat()}])
        target = back if back.startswith("/review") else "/review"
        return redirect(target + ("&" if "?" in target else "?") + "msg=discarded")

    @app.get("/review/golden-candidates.json")
    def review_golden_candidates(request: Request, subject: str = "english") -> Response:
        """要確認を人が確かめた問題を、見本集に足す形（JSON の items）で出す（第 7 回のレビュー B。任意）。"""
        if not review_ok(request):
            return redirect("/review/login")
        with sessions() as s:
            gs = golden.golden_set(s, subject)
            have = {x.id for x in gs.samples} if gs else set()
            items = review.golden_candidates(s, subject, have)
        return Response(json.dumps({"items": items}, ensure_ascii=False, indent=1) + "\n",
                        media_type="application/json; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="golden_candidates_{subject}.json"'})

    @app.get("/review/login")
    def review_login_page(request: Request, msg: str = "") -> Response:
        if review_ok(request):
            return redirect("/review")
        return render(request, "review_login.html", msg=msg)

    @app.post("/review/login")
    def review_login(password: str = Form("")) -> Response:
        if not review.allowed(settings.review_password, review.token(password)):
            return redirect("/review/login?msg=wrong")
        resp = redirect("/review")
        resp.set_cookie(review.COOKIE, review.token(password), max_age=30 * 24 * 3600, httponly=True,
                        samesite="lax")
        return resp

    @app.post("/review/logout")
    def review_logout() -> Response:
        resp = redirect("/")
        resp.delete_cookie(review.COOKIE)
        return resp

    @app.get("/healthz")
    def healthz() -> dict[str, bool]:
        return {"ok": True}

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> Response:
        if request.url.path.endswith(".json") or request.url.path.startswith("/api/"):
            return JSONResponse({"ok": False, "error": exc.detail}, status_code=exc.status_code)
        return render(request, "error.html", status_code=exc.status_code, message=exc.detail)

    app.state.sessions = sessions
    app.state.started = time.time()
    return app
