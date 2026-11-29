"""ADM-01/06/07/08/09/10, GLB-08/10: FastAPI entry (Jinja2 + HTMX, adapted v1 UI): settings for run creation, model lists, connections, and Dev. Artifacts;
dashboard with SSE, rule selection, two auto-approval switches, regeneration/removal/run deletion; COMMAND approve/deny with reason and FINALIZE approve/edit,
excluding severity/CCI edits and denial; output downloads, pause/resume, and local Admin endpoints POST /internal/approval and /internal/notify (127.0.0.1 only,
GUIDE §3). Supported display languages: English by default and Korean (GLB-10). Use short labels with explanations only in tooltips (ADM-01 revision 29).
Run: python -m app.main [--workflow-version 4.1|4.2|5] [--port 8000] [--runs runs] [--db stiggen.db]"""
import argparse
import asyncio
import json
import logging
import pathlib
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates
from tools_srv.dashboard_manager.render import HUMAN_MD_MARKER

from app.components.admin import Admin, ApprovalError, ProcessEngineFactory, RunStateError
from app.components.xccdf_io import list_xccdf_files
from app.config import AGENTS, D6_DEFAULTS, D7_DEFAULTS, D8_DEFAULTS, DEFAULT_PORTS, LANGUAGES, PROVIDERS, SEARCH_MODEL_DEFAULTS, LlmConfig, RunConfig, TargetConfig
from app.sse import EventBroker

TEMPLATES = pathlib.Path(__file__).resolve().parent / "templates"
LOCAL_HOSTS = ("127.0.0.1", "::1", "localhost", "testclient")
DEFAULT_LANG = "en"  # ADM-01 (revision 29).

# ADM-01 (revision 29): Supported-language catalogs for budget, interval, timeout, Search model, and port labels (GLB-10); units use BUDGET_UNITS.
BUDGET_NAMES: dict = {
    "en": {
        "tool_calls_per_rule": "Tool calls per rule",
        "tool_calls_per_candidate": "Tool calls per candidate",
        "target_state_rewrite": "Semantic adjustments", "check_rewrite": "Check syntax adjustments", "fix_rewrite": "Fix syntax adjustments",
        "cap_overrun_turns": "Tool calls after the limit",
        "bootstrap_tool_calls": "Bootstrap total tool calls", "bootstrap_search": "Bootstrap searches", "version_retry": "Version retries", "watch_tool_calls": "Tool calls per failure analysis",
        "command_timeout_s": "Command timeout", "server_startup_timeout_s": "Tool server startup wait",
        "backoff_base_s": "API backoff base", "api_retry": "API retries", "llm_max_output_tokens": "LLM max output tokens",
        "embedding_model": "Embedding model", "reranker_model": "Reranker model", "device": "Device",
        "admin": "Admin", "dashboard_manager": "Dashboard Manager", "search": "Search", "executor": "Executor",
    },
    "ko": {
        "tool_calls_per_rule": "rule당 도구 호출",
        "tool_calls_per_candidate": "시도당 도구 호출",
        "target_state_rewrite": "의미 조정", "check_rewrite": "Check 문법 조정", "fix_rewrite": "Fix 문법 조정",
        "cap_overrun_turns": "상한 뒤 도구 호출",
        "bootstrap_tool_calls": "Bootstrap total tool calls", "bootstrap_search": "부트스트랩 검색", "version_retry": "버전 재시도", "watch_tool_calls": "실패 분석당 도구 호출",
        "command_timeout_s": "명령 시간 제한", "server_startup_timeout_s": "도구 서버 시작 대기",
        "backoff_base_s": "API 백오프 기본", "api_retry": "API 재시도", "llm_max_output_tokens": "LLM 최대 출력 토큰",
        "embedding_model": "임베딩 모델", "reranker_model": "재정렬 모델", "device": "장치",
        "admin": "Admin", "dashboard_manager": "Dashboard Manager", "search": "Search", "executor": "Executor",
    },
}
# ADM-01 (revision 29): Units: counts, seconds, characters, tokens; no monetary units.
BUDGET_UNITS: dict = {
    "tool_calls_per_rule": "calls", "tool_calls_per_candidate": "calls",
    "target_state_rewrite": "times",
    "check_rewrite": "times", "fix_rewrite": "times", "cap_overrun_turns": "times",
    "bootstrap_tool_calls": "calls", "bootstrap_search": "times", "version_retry": "times",
    "watch_tool_calls": "calls",
    "command_timeout_s": "seconds", "server_startup_timeout_s": "seconds", "backoff_base_s": "seconds",
    "api_retry": "times", "llm_max_output_tokens": "tokens",
}
UNIT_NAMES: dict = {
    "en": {"times": "times", "calls": "calls", "candidates": "times", "events": "events", "seconds": "seconds", "tokens": "tokens",
           "characters": "characters", "results": "results"},
    "ko": {"times": "회", "calls": "회", "candidates": "회", "events": "개 사건", "seconds": "초", "tokens": "토큰", "characters": "글자", "results": "개"},
}
# Split D8 into time and size sections to keep units consistent within each section.
D8_TIME_KEYS: tuple = ("command_timeout_s", "server_startup_timeout_s", "backoff_base_s", "api_retry")

# GLB-10: Supported-language catalogs: English (default) and Korean. Templates select by lang; tips are hover descriptions.
log = logging.getLogger("stiggen.admin.http")

LABELS: dict = {
    "en": {"credentials_note": "Credentials are kept in memory only. Reenter the required fields after restarting the app; blank optional fields keep the current credentials.", "required": "Required",
           "new_run": "New run", "basic": "Basic", "product": "Target product name", "language": "Display language", "concurrency": "Concurrent rules",
           "always_approve": "Always approve command execution", "always_finalize": "Always approve rule finalization", "select_rules": "Select SRG rules",
           "input_assets": "Input assets", "library": "SRG/STIG Library path", "srg": "Input SRG", "no_srg": "No XCCDF files", "artifacts": "Dev. Artifacts folder path",
           "llm": "LLM", "provider": "Provider", "model": "Model", "api_key": "API key", "base_url": "Endpoint URL", "load_models": "Load model list",
           "check": "Check", "check_connection": "Check connection", "tools": "Toolset ports", "search_models": "Search models",
           "target": "Target system", "host": "Host", "port": "Port", "user": "Username", "secret": "Password or key file path",
           "budgets": "Budgets and limits", "sec_d6": "Retry and call budgets", "sec_d7": "Skill Manager", "sec_time": "Time limits",
           "documents": "Documents", "skipped": "Skipped files", "free": "free", "in_use": "in use", "this_server": "this server", "path_required": "Enter the folder path", "starting": "Starting…", "resuming": "Resuming…", "no_rules_selected": "No rules selected", "no_finalized": "No rules finalized", "credentials": "Credentials", "responded": "accepted a request",
           "embedding_db": "Embedding DB", "db_path": "DB path", "db_name": "DB name", "db_none": "Not built yet", "chunks": "Chunks", "built": "Built",
           "token_usage": "Provider-reported tokens", "token_input": "Input", "token_output": "Output", "token_cached": "Cached input", "token_unknown": "Calls without usage",
           "db_not_found": "No complete, compatible embedding DB in this folder; rebuild it from Dev. Artifacts", "db_name_mismatch": "Name does not match", "db_name_required": "Enter the DB name",
           "startup": {"servers": "Starting {server}", "target": "Checking target connection", "restoring": "Restoring progress",
                       "bootstrap": "Skill Manager bootstrap", "loading_models": "Loading search models", "reading": "Reading documents {done} / {total}",
                       "embedding": "Embedding documents {done} / {total}", "loading_index": "Loading saved index", "saving": "Saving index",
                       "ready": "Index ready", "elapsed": "{m}m {s}s"},
           "halted": "Stopped by an infrastructure error", "time": "Time", "component": "Component", "message": "Message", "details": "Details",
           "past_incidents": "Past incidents",
           "kinds": {"target_connection": "Target system connection lost", "tool_server_exited": "Tool server stopped",
                     "tool_server_error": "Tool server error", "mcp_connection": "Tool server connection lost", "llm_unavailable": "LLM API request failed", "llm_output_limit": "LLM response cut off",
                     "internal_error": "STIGer error", "output_failed": "Writing outputs failed", "admin_restarted": "Admin restarted during the run"},
           "connected": "Connected", "downloaded": "downloaded", "not_downloaded": "not downloaded", "unavailable": "unavailable", "start": "Start run", "runs": "Existing runs", "status": "Status", "total_rules": "Rules", "dashboard": "Dashboard",
           "delete": "Delete", "pending": "Pending approvals", "rules": "SRG rule processing status", "candidates": "Stages", "sm": "Skill Manager",
           "connection": "Target connection", "pause": "Pause", "resume": "Resume", "download_xccdf": "Download XCCDF", "download_md": "Download Dashboard md",
           "download_json": "Download Dashboard json", "update_snapshot": "Update snapshot", "updating_snapshot": "Updating snapshot...",
           "snapshot_updated": "Snapshot updated.", "snapshot_pause_first": "Pause or complete this run to update its snapshot.",
           "delete_run": "Delete run", "approve": "Approve", "deny": "Deny", "reason": "Reason",
           "edit": "Finalize with edits", "command_request": "Command execution approval", "finalize_request": "Rule finalization", "handled": "Already handled",
           "back": "Back to dashboard", "none": "None", "select_all": "Select all", "clear_all": "Clear all", "run_selected": "Run selected rules",
           "auto_warning": "Approving automatically", "auto_cmd": "commands run on the target", "auto_fin": "rule finalizations", "rule_id": "Rule identifier",
           "title": "Title", "kind": "Kind", "where": "Rule", "created": "Created", "respond": "Respond", "progress": "Progress",
           "severity": "Severity", "discussion": "Discussion", "check_text": "Check text", "fix_text": "Fix text", "content": "Content", "attachment": "Attachment",
           "purpose": "Purpose", "command": "Command", "snapshot": "Take a snapshot of the target system before starting the run.",
           "buckets": {"generating": "generating", "reviewing": "awaiting approval", "finalized": "finalized", "failed": "failed"},
           "tips": {"embedding_db": "Dev. Artifacts are indexed once and reused automatically while their contents and embedding model stay the same.",
                    "always_approve": "Commands run on the target system without asking you first.",
                    "always_finalize": "Verified rules are finalized without your review.",
                    "select_rules": "After the run is created, choose on the dashboard which SRG rules to process.",
                    "concurrency": "Number of SRG rules processed at the same time.",
                    "retry_rule": "Delete every rule generated for this SRG rule and generate it again on Resume.",
                    "delete_rule": "Delete every rule generated for this SRG rule."},
           "confirm": {"delete_run": "Delete this run from the run list?", "retry_rule": "Regenerate this SRG rule from scratch?",
                       "delete_rule": "Delete every rule generated for this SRG rule?"}},
    "ko": {"credentials_note": "인증 정보는 메모리에만 보관됩니다. 앱 재시작 후 필수 항목을 다시 입력하세요. 선택 항목을 비워 두면 현재 인증 정보를 유지합니다.", "required": "필수",
           "new_run": "새 run", "basic": "기본", "product": "대상 제품명", "language": "표시 언어", "concurrency": "동시 처리 rule 수",
           "always_approve": "명령 실행 항상승인", "always_finalize": "rule 확정 항상승인", "select_rules": "SRG rule 선택",
           "input_assets": "입력 자료", "library": "SRG/STIG Library 경로", "srg": "입력 SRG", "no_srg": "XCCDF 파일 없음", "artifacts": "Dev. Artifacts 폴더 경로",
           "llm": "LLM", "provider": "provider", "model": "모델", "api_key": "API key", "base_url": "Endpoint URL", "load_models": "모델 목록 불러오기",
           "check": "확인", "check_connection": "연결 확인", "tools": "Toolset 포트", "search_models": "Search 모델",
           "target": "대상 시스템", "host": "host", "port": "port", "user": "사용자", "secret": "비밀번호 또는 키 파일 경로",
           "budgets": "예산과 제한", "sec_d6": "재시도·호출 예산", "sec_d7": "Skill Manager", "sec_time": "시간 제한",
           "documents": "문서", "skipped": "건너뛴 파일", "free": "비어 있음", "in_use": "사용 중", "this_server": "이 서버", "path_required": "폴더 경로를 입력하세요", "starting": "시작하는 중…", "resuming": "재개하는 중…", "no_rules_selected": "고른 rule이 없습니다", "no_finalized": "확정된 규칙 없음", "credentials": "인증 정보", "responded": "요청 수락",
           "embedding_db": "임베딩 DB", "db_path": "DB 경로", "db_name": "DB 이름", "db_none": "아직 만들지 않음", "chunks": "조각", "built": "만든 날짜",
           "token_usage": "제공자 응답 토큰", "token_input": "입력", "token_output": "출력", "token_cached": "캐시 입력", "token_unknown": "사용량 미확인 호출",
           "db_not_found": "이 폴더에 완전하고 호환되는 임베딩 DB가 없습니다. Dev. Artifacts에서 다시 생성하세요", "db_name_mismatch": "이름이 다릅니다", "db_name_required": "DB 이름을 입력하세요",
           "startup": {"servers": "{server} 시작", "target": "대상 연결 확인", "restoring": "진행 복원", "bootstrap": "Skill Manager 부트스트랩",
                       "loading_models": "검색 모델 불러오기", "reading": "문서 읽기 {done} / {total}", "embedding": "문서 임베딩 {done} / {total}",
                       "loading_index": "저장된 색인 불러오기", "saving": "색인 저장", "ready": "색인 완료", "elapsed": "{m}분 {s}초"},
           "halted": "인프라 오류로 멈춤", "time": "시각", "component": "구성요소", "message": "내용", "details": "상세",
           "past_incidents": "지난 오류",
           "kinds": {"target_connection": "대상 시스템 연결 끊김", "tool_server_exited": "도구 서버 종료", "tool_server_error": "도구 서버 오류",
                     "mcp_connection": "도구 서버 연결 끊김", "llm_unavailable": "LLM API 요청 실패", "llm_output_limit": "LLM 응답 잘림", "internal_error": "STIGer 오류",
                     "output_failed": "산출 실패", "admin_restarted": "run 중 Admin 재시작"},
           "connected": "접속됨", "downloaded": "내려받음", "not_downloaded": "내려받지 않음", "unavailable": "쓸 수 없음", "start": "run 시작", "runs": "run 목록", "status": "상태", "total_rules": "rule 수", "dashboard": "대시보드",
           "delete": "삭제", "pending": "대기 중인 승인", "rules": "SRG rule 처리 상태", "candidates": "단계", "sm": "Skill Manager",
           "connection": "대상 연결", "pause": "중단", "resume": "재개", "download_xccdf": "XCCDF 다운로드", "download_md": "Dashboard md 다운로드",
           "download_json": "Dashboard json 다운로드", "update_snapshot": "스냅샷 업데이트", "updating_snapshot": "스냅샷 저장 중...",
           "snapshot_updated": "스냅샷을 업데이트했습니다.", "snapshot_pause_first": "run을 중단하거나 완료한 뒤 스냅샷을 업데이트하세요.",
           "delete_run": "run 삭제", "approve": "승인", "deny": "거부", "reason": "사유",
           "edit": "수정해 확정", "command_request": "명령 실행 승인", "finalize_request": "rule 확정", "handled": "처리된 요청",
           "back": "대시보드로", "none": "없음", "select_all": "모두 선택", "clear_all": "모두 해제", "run_selected": "선택한 rule 실행",
           "auto_warning": "자동 승인 중", "auto_cmd": "대상 시스템 명령", "auto_fin": "rule 확정", "rule_id": "rule 식별자",
           "title": "제목", "kind": "종류", "where": "rule", "created": "요청 시각", "respond": "응답", "progress": "진행률",
           "severity": "severity", "discussion": "discussion", "check_text": "check text", "fix_text": "fix text", "content": "내용", "attachment": "첨부",
           "purpose": "용도", "command": "명령", "snapshot": "run 시작 전 대상 시스템의 스냅샷을 찍어 두세요.",
           "buckets": {"generating": "생성", "reviewing": "최종 승인 대기", "finalized": "확정", "failed": "실패"},
           "tips": {"embedding_db": "Dev. Artifacts 내용과 임베딩 모델이 같으면 기존 DB를 자동 재사용합니다.",
                    "always_approve": "대상 시스템 명령을 묻지 않고 실행한다.", "always_finalize": "검증을 통과한 rule을 검토 없이 확정한다.",
                    "select_rules": "run을 만든 뒤 대시보드에서 처리할 SRG rule을 고른다.", "concurrency": "동시에 처리하는 SRG rule 수.",
                    "retry_rule": "이 SRG rule에서 만든 rule을 모두 지우고 재개할 때 다시 만든다.", "delete_rule": "이 SRG rule에서 만든 rule을 모두 지운다."},
           "confirm": {"delete_run": "이 run을 목록에서 지울까요?", "retry_rule": "이 SRG rule을 처음부터 다시 만들까요?",
                       "delete_rule": "이 SRG rule에서 만든 rule을 모두 지울까요?"}},
}


def _lang(value) -> str:
    """GLB-10: Valid display language, defaulting to English."""
    return value if value in LANGUAGES else DEFAULT_LANG


def db_line(info: dict, L: dict) -> str:
    """ADM-07 (revision 31): Embedding DB summary: name, model, document count, chunk count, creation date."""
    built = str(info.get("built_at") or "")[:16].replace("T", " ")
    return f"{info['name']} · {info.get('model') or '-'} · {L['documents']} {info.get('documents') or 0:,} · {L['chunks']} {info.get('chunks') or 0:,} · {L['built']} {built}"


def startup_text(progress: dict, lang: str) -> str:
    """ADM-07 (revision 31): Startup summary, e.g. Search · Embedding documents 1,234 / 5,322 · 7m 12s."""
    S, names = LABELS[lang]["startup"], BUDGET_NAMES[lang]
    server = names.get(progress.get("server"), progress.get("server") or "")
    search = progress.get("search") or {}
    if progress["stage"] == "servers" and search.get("phase") in S:
        fmt = lambda n: f"{n:,}" if isinstance(n, int) else "?"  # noqa: E731
        parts = [server, S[search["phase"]].format(done=fmt(search.get("done")), total=fmt(search.get("total")))]
    else:
        parts = [S[progress["stage"]].format(server=server)]
    m, s = divmod(int(progress.get("elapsed_s") or 0), 60)
    return " · ".join(parts + [S["elapsed"].format(m=m, s=s)])


def _number(text: str):
    """ADM-01: Parse numeric input as int or float."""
    text = str(text).strip()
    return float(text) if any(c in text for c in ".eE") else int(text)


def config_from_form(form, workflow_version: str = "7") -> RunConfig:
    """ADM-01: Settings form → RunConfig, keeping API keys/secrets in memory only."""
    flag = lambda name: form.get(name) in ("true", "on", "1")  # noqa: E731
    cfg = RunConfig(product_name=form.get("product_name", "").strip(), workflow_version=workflow_version,
                    library_path=form.get("library_path", "").strip(),
                    srg_file=form.get("srg_file", "").strip(), dev_artifacts_path=form.get("dev_artifacts_path", "").strip(),
                    embedding_db_path=form.get("embedding_db_path", "").strip(), embedding_db_name=form.get("embedding_db_name", "").strip(),
                    language=_lang(form.get("language")), always_approve=flag("always_approve"), always_finalize=flag("always_finalize"),
                    select_rules=flag("select_rules"),
                    vmx_path=form.get("vmx_path", "").strip(),
                    vmrun_path=form.get("vmrun_path", "").strip(),
                    baseline_snapshot=form.get("baseline_snapshot", "noncompliant").strip(),
                    reconnect_wait_s=int(form.get("reconnect_wait_s") or 300),
                    reconnect_interval_s=int(form.get("reconnect_interval_s") or 10))
    for a in AGENTS:
        cfg.llm[a] = LlmConfig(provider=form.get(f"{a}_provider", ""), model=form.get(f"{a}_model", ""),
                               api_key=form.get(f"{a}_api_key", ""), base_url=form.get(f"{a}_base_url") or None)
    for t in DEFAULT_PORTS:
        if form.get(f"port_{t}"):
            cfg.ports[t] = int(form[f"port_{t}"])
    for k in SEARCH_MODEL_DEFAULTS:  # GUIDE §3 D2: Search model names and device.
        if form.get(f"search_{k}", "").strip():
            cfg.search_models[k] = form[f"search_{k}"].strip()
    cfg.target = TargetConfig(host=form.get("target_host", ""), port=int(form.get("target_port") or 22), user=form.get("target_user", ""),
                              secret=form.get("target_secret", ""), sudo_secret=form.get("target_sudo_secret", ""))
    if form.get("d5"):
        cfg.d5_concurrent_rules = int(form["d5"])
    for prefix, attr, keys in (("d6", "d6", D6_DEFAULTS), ("d7", "d7", D7_DEFAULTS), ("d8", "d8", D8_DEFAULTS)):
        for k in keys:
            if str(form.get(f"{prefix}_{k}", "")).strip():
                getattr(cfg, attr)[k] = _number(form[f"{prefix}_{k}"])
    if workflow_version in ("6", "7"):
        cfg.d6.pop("target_state_rewrite", None)
    return cfg


def create_app(admin: Admin, workflow_version: str = "7") -> FastAPI:
    """ADM-01~10: Routes for Admin with an engine (ProcessEngineFactory in production)."""
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        for ctx in list(admin.runs.values()):
            if ctx.engine is not None or ctx.startup_task is not None:
                await admin.pause_run(ctx.run_id)
    if workflow_version not in ("4.1", "4.2", "5", "5.1", "6", "7"):
        raise ValueError("workflow_version must be 4.1, 4.2, 5, 5.1, 6, or 7")
    app = FastAPI(title="STIGer", version=workflow_version, lifespan=lifespan)
    templates = Jinja2Templates(directory=str(TEMPLATES))
    templates.env.globals["workflow_version"] = workflow_version
    templates.env.filters["fromjson"] = json.loads
    # ADM-07 (revision 31): Extract N from <run>:<rule>:cN; display SRG and candidate numbers instead of internal IDs.
    templates.env.filters["cand_no"] = lambda cid: str(cid).rsplit(":c", 1)[-1] if cid else ""

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        """ADM-07/10: Log unhandled exceptions and return JSON reasons for UI JSON requests so the UI can display them."""
        log.exception("request failed: %s %s", request.method, request.url.path)
        reason = f"{type(exc).__name__}: {exc}"
        if "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"ok": False, "message": reason, "detail": reason}, status_code=500)
        return Response(f"Internal Server Error: {reason}", status_code=500, media_type="text/plain")

    def page(request: Request, name: str, lang: str, **ctx):
        """GLB-10: Render a template with display language and labels."""
        return templates.TemplateResponse(request, name, dict(ctx, lang=lang, L=LABELS[lang], B=BUDGET_NAMES[lang], U=UNIT_NAMES[lang],
                                                                 UNITS=BUDGET_UNITS, D8_TIME=D8_TIME_KEYS))

    def run_lang(run_id: str) -> str:
        """GLB-10: Run display language; nonexistent runs return 404."""
        row = admin.run_row(run_id)
        if row is None:
            raise HTTPException(404, "no such run")
        return _lang(row["language"])

    def settings_page(request: Request, lang: str, error: str | None = None, values: dict | None = None):
        """ADM-01: Settings/run list. values preserves entered fields after language changes or failed creation without persisting them (revision 31)."""
        runs = [dict(r, total_rules=len(admin.selected_rules(r["run_id"]))) for r in admin.list_runs()]
        return page(request, "index.html", lang, runs=runs, error=error, agents=AGENTS, providers=PROVIDERS, ports=DEFAULT_PORTS,
                    defaults=RunConfig(workflow_version=workflow_version),
                    V=values or {})

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, lang: str = DEFAULT_LANG, error: str | None = None):
        """ADM-01: Settings for run creation and run list."""
        return settings_page(request, _lang(lang), error)

    @app.get("/legacy/runs")
    def legacy_runs():
        """Read-only index for prior workflow records, omitted from the ordinary GUI."""
        return [{"run_id": row["run_id"], "created_at": row["created_at"],
                 "status": row["status"],
                 "export_json": f"/run/{row['run_id']}/download/export.json"}
                for row in admin.legacy_runs()]

    @app.post("/", response_class=HTMLResponse)
    async def index_keep(request: Request, lang: str = DEFAULT_LANG):
        """ADM-01/GLB-10 (revision 31): Switch settings language while preserving entered values."""
        return settings_page(request, _lang(lang), values=dict(await request.form()))

    @app.get("/library", response_class=HTMLResponse)
    def library(request: Request, path: str = "", lang: str = DEFAULT_LANG, selected: str = ""):
        """ADM-01: Library XCCDF list for SRG selection, initially loaded from the default path. Preserve selected SRG when rerendering."""
        lang = _lang(lang)
        return page(request, "_library.html", lang, files=list_xccdf_files(path), selected=selected)

    @app.post("/models")
    async def models(request: Request):
        """ADM-10(a): Load model list."""
        from app.llm.client import list_models

        form = await request.form()
        try:
            found = await list_models(form.get("provider", ""), form.get("api_key", ""), form.get("base_url") or None)
        except Exception as exc:  # noqa: BLE001 — Display the reason without API keys.
            return JSONResponse({"ok": False, "detail": f"{type(exc).__name__}: {exc}"})
        return JSONResponse({"ok": True, "models": found})

    @app.post("/check/connection")
    async def check_connection(request: Request):
        """ADM-10(a): Check llm_<agent> (model listing and selected model), artifacts (supported/skipped document counts, SR-01),
        ports (free Toolset ports; allow this server's Admin port), target (Executor SSH connection only, EX-05/architecture §8),
        or search_models (local embedding/reranking downloads and device availability, GUIDE §3 D2)."""
        form = await request.form()
        kind = form.get("kind", "")
        L = LABELS[_lang(form.get("language"))]
        try:
            if kind == "ports":
                return JSONResponse(_check_ports(form, request.url.port, L))
            if kind == "target":
                return JSONResponse(await _check_target(form, L))
            if kind == "search_models":
                return JSONResponse(await asyncio.to_thread(_check_search_models, form, L))
            if kind.startswith("llm_") and kind[4:] in AGENTS:
                from app.llm.client import list_models, probe_model

                a = kind[4:]
                provider, key, base = form.get(f"{a}_provider", ""), form.get(f"{a}_api_key", ""), form.get(f"{a}_base_url") or None
                found = await list_models(provider, key, base)
                model = form.get(f"{a}_model", "")
                if not (model and model in found):
                    return JSONResponse({"ok": False, "detail": f"{model or '-'} not in {len(found)} models"})
                # Revision 31: Some servers expose lists without keys; also verify a real request using the key/model.
                await probe_model(provider, model, key, base)
                return JSONResponse({"ok": True, "detail": f"{model} · {L['responded']}"})
            if kind == "embedding_db":  # ADM-01/10 (revision 31): Verify existing embedding DB, matching name, and build metadata.
                from tools_srv.search.index import db_info

                raw, name = str(form.get("embedding_db_path", "")).strip(), str(form.get("embedding_db_name", "")).strip()
                if not raw:
                    return JSONResponse({"ok": False, "detail": L["path_required"]})
                if not name:
                    return JSONResponse({"ok": False, "detail": L["db_name_required"]})
                info = db_info(raw)
                if info is None:
                    return JSONResponse({"ok": False, "detail": L["db_not_found"]})
                if info["name"] != name:
                    return JSONResponse({"ok": False, "detail": f"{L['db_name_mismatch']}: {info['name']}"})
                return JSONResponse({"ok": True, "detail": db_line(info, L)})
            if kind == "artifacts":
                raw = str(form.get("dev_artifacts_path", "")).strip()
                if not raw:  # Empty paths become current directory; reject as in run creation to avoid counting the wrong folder (SR-01).
                    return JSONResponse({"ok": False, "detail": L["path_required"]})
                folder = pathlib.Path(raw)
                if not folder.is_dir():
                    return JSONResponse({"ok": False, "detail": f"not a folder: {folder}"})
                from tools_srv.search.index import scan

                files, skipped = scan(folder)
                return JSONResponse({"ok": True, "detail": f"{L['documents']} {len(files):,} · {L['skipped']} {len(skipped):,}"})
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"ok": False, "detail": f"{type(exc).__name__}: {exc}"})
        return JSONResponse({"ok": False, "detail": f"unknown check {kind!r}"})

    def _check_ports(form, own_port, L) -> dict:
        """ADM-10(a): Check Toolset/Admin ports by binding 127.0.0.1; allow the Admin port already used by this server."""
        import socket

        parts, ok = [], True
        for name, default in DEFAULT_PORTS.items():
            port = int(form.get(f"port_{name}") or default)
            if name == "admin" and port == own_port:
                parts.append(f"{BUDGET_NAMES[_lang(form.get('language'))][name]} {port} {L['this_server']}")
                continue
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                try:
                    s.bind(("127.0.0.1", port))
                    state = L["free"]
                except OSError:
                    state, ok = L["in_use"], False
            parts.append(f"{BUDGET_NAMES[_lang(form.get('language'))][name]} {port} {state}")
        return {"ok": ok, "detail": " · ".join(parts)}

    def _check_search_models(form, L) -> dict:
        """ADM-10(a)/GUIDE §3 D2: Check local model cache (download on run startup if absent) and CUDA availability when selected."""
        from huggingface_hub import snapshot_download

        parts, ok = [], True
        for key in ("embedding_model", "reranker_model"):
            name = (form.get(f"search_{key}") or SEARCH_MODEL_DEFAULTS[key]).strip()
            try:
                snapshot_download(name, local_files_only=True)
                parts.append(f"{name} {L['downloaded']}")
            except Exception:  # noqa: BLE001 — Not cached.
                parts.append(f"{name} {L['not_downloaded']}")
                ok = False
        device = (form.get("search_device") or SEARCH_MODEL_DEFAULTS["device"]).strip()
        if device.startswith("cuda"):
            import torch

            usable = torch.cuda.is_available()
            parts.append(f"{device} {torch.cuda.get_device_name(0) if usable else L['unavailable']}")
            ok = ok and usable
        else:
            parts.append(device)
        return {"ok": ok, "detail": " · ".join(parts)}

    async def _check_target(form, L) -> dict:
        """ADM-10(a)/EX-05: Validate the target authentication used by this workflow."""
        import asyncio
        import os
        import subprocess
        import sys

        if workflow_version in ("6", "7"):
            from tools_srv.executor.ssh import FreshSshTarget, TargetConfig as SshTargetConfig
            try:
                target = FreshSshTarget(SshTargetConfig(
                    host=form.get("target_host", ""), port=int(form.get("target_port") or 22),
                    username=form.get("target_user", ""), key_path=form.get("target_secret", ""),
                    sudo_password=form.get("target_sudo_secret", "")))
                try:
                    await asyncio.to_thread(target.verify_alive)
                finally:
                    target.close()
                return {"ok": True, "detail": L["connected"]}
            except (OSError, ValueError, ConnectionError) as exc:
                return {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}

        env = dict(os.environ, STIGGEN_TARGET_SECRET=form.get("target_secret", ""))
        args = [sys.executable, "-m", "tools_srv.executor.check", "--target-host", form.get("target_host", ""), "--target-port",
                str(form.get("target_port") or 22), "--target-user", form.get("target_user", "")]
        proc = await asyncio.to_thread(subprocess.run, args, cwd=str(pathlib.Path(__file__).resolve().parents[1]), env=env, capture_output=True,
                                       text=True, timeout=60)
        lines = [ln for ln in (proc.stdout or "").splitlines() if ln.startswith("{")]
        err = (proc.stderr or "").strip().splitlines()
        out = json.loads(lines[-1]) if lines else {"connected": False, "error": err[-1] if err else "no result"}
        if out.get("connected"):
            return {"ok": True, "detail": L["connected"]}
        return {"ok": False, "detail": str(out.get("error"))}

    @app.post("/run")
    async def create_run(request: Request):
        """ADM-01/03/04: Create run, optionally select SRG rules on dashboard, then start and await bootstrap. Display failures on settings."""
        form = await request.form()
        try:
            cfg = config_from_form(form, workflow_version=workflow_version)
            run_id = admin.create_run(cfg)
        except Exception as exc:  # noqa: BLE001 — Display the reason without API keys.
            # Revision 31: Preserve entered settings while displaying the error, avoiding reentry.
            return settings_page(request, _lang(form.get("language")), f"{type(exc).__name__}: {exc}", dict(form))
        if cfg.select_rules:
            return RedirectResponse(f"/run/{run_id}", status_code=303)
        started = admin.schedule_start_run(run_id)
        suffix = "" if started.get("ok") else f"?error=startup: {started.get('reason')}"
        return RedirectResponse(f"/run/{run_id}{suffix}", status_code=303)

    @app.post("/run/{run_id}/start")
    async def start_selected(request: Request, run_id: str):
        """ADM-03 (revision 29): Start selected rules with the specified concurrency."""
        run_lang(run_id)
        form = await request.form()
        # ADM-09 (revision 31): After Admin restart, collect API keys/target secret again without persisting them.
        try:
            if admin.context(run_id).needs_secrets:
                admin.enter_secrets(run_id, {a: form.get(f"{a}_api_key", "") for a in AGENTS},
                                    form.get("target_secret", ""), form.get("target_sudo_secret", ""))
            chosen = admin.select_rules(run_id, form.getlist("group_ids"), int(form.get("d5") or 0) or None)
        except RunStateError as exc:
            return RedirectResponse(f"/run/{run_id}?error={exc}", status_code=303)
        if not chosen:  # ADM-03 (revision 31): Do not start with no selected rules.
            return RedirectResponse(f"/run/{run_id}?error={LABELS[run_lang(run_id)]['no_rules_selected']}", status_code=303)
        started = admin.schedule_start_run(run_id)
        suffix = "" if started.get("ok") else f"?error=startup: {started.get('reason')}"
        return RedirectResponse(f"/run/{run_id}{suffix}", status_code=303)

    @app.post("/run/{run_id}/selection")
    async def save_selection(request: Request, run_id: str):
        """ADM-03 (revision 31): Persist each dashboard selection change so rerendering preserves it."""
        run_lang(run_id)
        form = await request.form()
        try:
            n = admin.select_rules(run_id, form.getlist("group_ids"), int(form.get("d5") or 0) or None)
        except (RunStateError, ValueError) as exc:
            return JSONResponse({"ok": False, "message": str(exc)}, status_code=409)
        return {"ok": True, "selected": n}

    @app.get("/run/{run_id}", response_class=HTMLResponse)
    async def dashboard(request: Request, run_id: str, error: str | None = None,
                        snapshot_updated: bool = False, activity_page: int = 0):
        """ADM-07/10: Dashboard."""
        lang = run_lang(run_id)
        return page(request, "dashboard.html", lang, run=admin.run_row(run_id), error=error,
                    snapshot_updated=snapshot_updated,
                    workflow_version=admin.context(run_id).config.workflow_version,
                    **(await _fragment(run_id, activity_page)))

    async def _fragment(run_id: str, activity_page: int = 0) -> dict:
        """ADM-07/10: Dashboard body context."""
        ctx = admin.context(run_id)
        status = await admin.status(run_id)
        row = admin.run_row(run_id)
        missing = admin._missing_credentials(ctx.config)
        activity = await admin.agent_activity(run_id)
        items = activity["items"]
        page_index = min(max(0, activity_page), max(0, (len(items) - 1) // 25))
        activity["counts"] = {"model": sum(i["kind"] == "model" and not i.get("not_dispatched") for i in items),
                              "tool": sum(i["kind"] == "tool" and i["phase"] != "requested" and not i.get("not_dispatched") for i in items),
                              "refused": sum(bool(i.get("not_dispatched")) for i in items)}
        activity.update(active=[item for item in items if item["live"]], total=len(items), page=page_index,
                        pages=max(1, (len(items) + 24) // 25), items=items[page_index * 25:(page_index + 1) * 25])
        rules = admin.rules(run_id)
        failure_reasons = await admin.rule_failure_reasons(run_id, rules)
        return {"status": status, "agent_activity": activity, "rules": rules, "failure_reasons": failure_reasons,
                "candidates": admin.candidates(run_id), "pending": ctx.queue.pending(),
                "missing_target_secret": not bool(ctx.config.target.secret),
                "missing_sudo_secret": ctx.config.workflow_version == "6" and not bool(ctx.config.target.sudo_secret),
                "missing_api_keys": [a for a in AGENTS if f"{a} API key" in missing],
                "run_models": {a: {"provider": ctx.config.llm[a].provider, "model": ctx.config.llm[a].model} for a in AGENTS},
                "always_approve": ctx.queue.always_approve, "always_finalize": ctx.queue.always_finalize,
                "srg_of": admin.srg_ids(run_id), "startup_active": ctx.startup is not None, "can_select": row["status"] is None and ctx.startup is None, "needs_secrets": ctx.needs_secrets, "embedding_db": admin.embedding_db(run_id), "running": row["status"] == "RUNNING", "has_queued": admin.has_queued(run_id),
                "incidents": admin.incidents(run_id, open_only=True), "past_incidents": admin.incidents(run_id),
                "d5": ctx.config.d5_concurrent_rules,
                "can_update_snapshot": (ctx.config.workflow_version == "7" and
                                        row["status"] in ("PAUSED", "COMPLETED") and
                                        ctx.startup is None and not row["archived"])}

    @app.get("/run/{run_id}/fragment", response_class=HTMLResponse)
    async def fragment(request: Request, run_id: str, activity_page: int = 0):
        """ADM-07: Dashboard body for polling/SSE refresh."""
        lang = run_lang(run_id)
        return page(request, "_dashboard_body.html", lang, run=admin.run_row(run_id), **(await _fragment(run_id, activity_page)))

    @app.get("/run/{run_id}/status")
    async def status(run_id: str):
        """ADM-07: Progress JSON."""
        run_lang(run_id)
        return JSONResponse(await admin.publish_status(run_id))

    @app.get("/run/{run_id}/startup")
    async def run_startup(run_id: str):
        """ADM-07 (revision 31): Current run startup/resume stage."""
        lang = run_lang(run_id)
        prog = admin.startup_progress(run_id)
        return {"active": prog is not None, "text": startup_text(prog, lang) if prog else ""}

    @app.get("/startup")
    async def any_startup(lang: str | None = None):
        """ADM-07 (revision 31): Startup stage of the run launched from settings."""
        prog = admin.startup_progress()
        return {"active": prog is not None, "text": startup_text(prog, _lang(lang)) if prog else ""}

    @app.get("/run/{run_id}/events")
    async def events(run_id: str):
        """ADM-07: SSE."""
        run_lang(run_id)
        return StreamingResponse(admin.broker.stream(run_id), media_type="text/event-stream")

    @app.post("/run/{run_id}/always_approve")
    async def always_approve(run_id: str, enabled: str = Form(...)):
        """ADM-01/06: Toggle automatic command approval."""
        try:
            admin.set_always_approve(run_id, enabled == "true")
        except RunStateError as exc:
            raise HTTPException(409, str(exc)) from exc
        return RedirectResponse(f"/run/{run_id}", status_code=303)

    @app.post("/run/{run_id}/automation")
    async def automation(run_id: str, flag: str = Form(...), enabled: str = Form(...)):
        """ADM-06/10(c): Dashboard auto-approval switch: commands for execution, decisions for rule finalization (GLB-08)."""
        try:
            if flag == "commands":
                admin.set_always_approve(run_id, enabled == "true")
            elif flag == "decisions":
                admin.set_always_finalize(run_id, enabled == "true")
            else:
                raise HTTPException(400, "unknown switch")
        except RunStateError as exc:
            raise HTTPException(409, str(exc)) from exc
        return RedirectResponse(f"/run/{run_id}", status_code=303)

    def _row_action(fn, run_id: str, *args) -> JSONResponse:
        """ADM-10(b): Regenerate/remove action returning JSON {ok, message}."""
        try:
            out = fn(run_id, *args)
        except RunStateError as exc:
            return JSONResponse({"ok": False, "message": str(exc)})
        return JSONResponse(dict(out, ok=True))

    @app.post("/run/{run_id}/rule/{rule_id}/retry")
    async def retry_rule(run_id: str, rule_id: str):
        """ADM-10(b): Regenerate a rule."""
        return _row_action(admin.retry_rule, run_id, rule_id)

    @app.post("/run/{run_id}/rule/{rule_id}/delete")
    async def delete_rule(run_id: str, rule_id: str):
        """Delete all generated output for one source rule."""
        return _row_action(admin.delete_rule, run_id, rule_id)

    @app.post("/run/{run_id}/delete")
    async def delete_run(request: Request, run_id: str):
        """ADM-10(b): Delete a run from the list only. Settings-list deletion returns JSON without reloading the page, preserving inputs (revision 31)."""
        lang = run_lang(run_id)
        as_json = "application/json" in request.headers.get("accept", "")
        try:
            admin.delete_run(run_id)
        except RunStateError as exc:
            if as_json:
                return JSONResponse({"ok": False, "message": str(exc)}, status_code=409)
            return RedirectResponse(f"/run/{run_id}?error={exc}", status_code=303)
        if as_json:
            return {"ok": True}
        return RedirectResponse(f"/?lang={lang}", status_code=303)

    @app.post("/run/{run_id}/pause")
    async def pause(run_id: str):
        """ADM-09: Pause."""
        try:
            await admin.pause_run(run_id, reason="user")
        except RunStateError as exc:
            raise HTTPException(409, str(exc)) from exc
        return RedirectResponse(f"/run/{run_id}", status_code=303)

    @app.post("/run/{run_id}/snapshot/update")
    async def update_snapshot(run_id: str):
        """Explicitly replace this v7 run's snapshot of the current target."""
        try:
            await admin.update_snapshot(run_id)
        except Exception as exc:  # VMware errors must be visible in the dashboard.
            log.exception("snapshot update failed for %s", run_id)
            return RedirectResponse(f"/run/{run_id}?error={quote(str(exc), safe='')}", status_code=303)
        return RedirectResponse(f"/run/{run_id}?snapshot_updated=true", status_code=303)

    @app.post("/run/{run_id}/resume")
    async def resume(request: Request, run_id: str):
        """ADM-09: Resume with reentered, never-persisted API keys/target secrets. Includes COMPLETED runs with queued regeneration (ADM-10)."""
        try:
            admin._writable_run(run_id)
        except RunStateError as exc:
            raise HTTPException(409, str(exc)) from exc
        form = dict(await request.form())
        ctx = admin.context(run_id)
        cfg = ctx.config
        for a in AGENTS:
            if form.get(f"{a}_api_key"):
                cfg.llm[a].api_key = form[f"{a}_api_key"]
        if form.get("target_secret"):
            cfg.target.secret = form["target_secret"]
        if form.get("target_sudo_secret"):
            cfg.target.sudo_secret = form["target_sudo_secret"]
        out = await admin.resume_run(run_id, cfg)
        suffix = "" if out.get("ok") else f"?error=resume refused: {out.get('reason')}"
        return RedirectResponse(f"/run/{run_id}{suffix}", status_code=303)

    @app.get("/approval/{approval_id}", response_class=HTMLResponse)
    def approval_page(request: Request, approval_id: str):
        """ADM-06: Approval screen."""
        row = _approval_row(approval_id)
        lang = run_lang(row["run_id"])
        payload = json.loads(row["payload_json"])
        return page(request, "approval.html", lang, row=row, payload=payload,
                    workflow_version=admin.context(row["run_id"]).config.workflow_version,
                    pretty=json.dumps(payload, ensure_ascii=False, indent=2),
                    srg_of=admin.srg_ids(row["run_id"]))

    def _approval_row(approval_id: str) -> dict:
        """ADM-06: One approval request, or 404 if absent."""
        for ctx in list(admin.runs.values()):
            row = ctx.queue.row(approval_id)
            if row:
                return row
        rows = admin._rows("SELECT * FROM approval_request WHERE approval_id=?", (approval_id,))
        if not rows:
            raise HTTPException(404, "no such approval request")
        return rows[0]

    @app.post("/approval/{approval_id}")
    async def respond(request: Request, approval_id: str):
        """ADM-06: Respond: COMMAND approve/deny with reason; FINALIZE approve/edit fields, excluding severity/CCI."""
        row = _approval_row(approval_id)
        form = await request.form()
        action = form.get("action")
        if row["kind"] == "COMMAND":
            response = {"status": "APPROVED"} if action == "approve" else {"status": "DENIED", "reason": form.get("reason") or None}
        elif action == "approve":
            response = {"status": "APPROVED"}
        elif action == "deny":
            response = {"status": "DENIED", "reason": form.get("reason") or None}
        else:
            original = json.loads(row["payload_json"])["fields"]
            fields = {"title": form.get("title", ""), "discussion": form.get("discussion", ""), "finding_statement": form.get("finding_statement", ""),
                      "check_commands": [command for command in form.getlist("check_command") if command.strip()],
                      "fix_commands": [command for command in form.getlist("fix_command") if command.strip()],
                      "severity": original["severity"], "cci": original["cci"]}
            response = {"status": "EDITED", "fields": fields}
        try:
            admin.context(row["run_id"]).queue.respond(approval_id, response)
        except ApprovalError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse(f"/run/{row['run_id']}", status_code=303)

    @app.get("/run/{run_id}/download/xccdf")
    async def download_xccdf(run_id: str):
        """ADM-08(a)."""
        run_lang(run_id)
        try:
            body = await admin.xccdf(run_id)
        except RunStateError as exc:
            raise HTTPException(409, str(exc)) from exc
        return Response(body, media_type="application/xml", headers={"Content-Disposition": f'attachment; filename="{run_id}-stig.xccdf.xml"'})

    @app.get("/run/{run_id}/download/fix_data.{fmt}")
    async def download_fix_data(run_id: str, fmt: str):
        if fmt not in ("json", "sh"):
            raise HTTPException(404)
        ctx = admin.context(run_id)
        if ctx.config.workflow_version not in ("6", "7"):
            raise HTTPException(404)
        from app.components.fix_data import FixLedger
        ledger = FixLedger(ctx.run_dir)
        body = ledger.path.read_text(encoding="utf-8") if fmt == "json" else ledger.script()
        return Response(body, media_type="application/json" if fmt == "json" else "text/x-shellscript",
                        headers={"Content-Disposition": f'attachment; filename="{run_id}-fix_data.{fmt}"'})

    @app.get("/run/{run_id}/download/export.{fmt}")
    async def download_dashboard(run_id: str, fmt: str):
        """ADM-08(b): Dashboard Manager export() as md or json."""
        run_lang(run_id)
        if fmt not in ("md", "json"):
            raise HTTPException(404)
        if admin.run_row(run_id)["status"] == "COMPLETED":
            path = admin.context(run_id).run_dir / "output" / f"export.{fmt}"
            if path.exists():
                current_md = False
                if fmt == "md":
                    with path.open("r", encoding="utf-8") as source:
                        current_md = source.readline().strip() == HUMAN_MD_MARKER
                if fmt == "json" or current_md:
                    return FileResponse(path, media_type="text/markdown" if fmt == "md" else "application/json",
                                        filename=f"{run_id}-export.{fmt}")
        try:
            out = await admin.export(run_id)
        except RunStateError as exc:
            raise HTTPException(409, str(exc)) from exc
        if fmt == "md":
            return Response(out["md"], media_type="text/markdown", headers={"Content-Disposition": f'attachment; filename="{run_id}-export.md"'})
        if fmt == "json":
            return Response(json.dumps(out["json"], ensure_ascii=False, indent=2), media_type="application/json",
                            headers={"Content-Disposition": f'attachment; filename="{run_id}-export.json"'})

    @app.get("/run/{run_id}/conflicts")
    async def conflicts(run_id: str):
        """ADM-08(c)."""
        run_lang(run_id)
        try:
            return JSONResponse(await admin.conflicts(run_id))
        except RunStateError as exc:
            raise HTTPException(409, str(exc)) from exc

    def _local_only(request: Request) -> None:
        """GUIDE §3: Internal endpoints accept only requests from 127.0.0.1."""
        if (request.client.host if request.client else "") not in LOCAL_HOSTS:
            raise HTTPException(403, "internal endpoint")

    @app.post("/internal/approval")
    async def internal_approval(request: Request):
        """EX-03/ADM-06 (GUIDE §3): Await a response to an Executor COMMAND approval request; local requests only."""
        _local_only(request)
        payload = await request.json()
        run_id = payload.get("run") or _only_running_run()
        kind = payload.get("kind", "COMMAND")
        try:
            return JSONResponse(await admin.context(run_id).queue.request(kind, payload, payload.get("rule"), payload.get("candidate")))
        except ApprovalError as exc:
            raise HTTPException(400, str(exc)) from exc

    def _only_running_run() -> str:
        """ADM-05 (revision 25): Only one run executes at a time; route Executor requests to that run."""
        running = [r["run_id"] for r in admin.list_runs() if r["status"] == "RUNNING"]
        if len(running) != 1:
            raise HTTPException(409, "cannot tell which run the request belongs to")
        return running[0]

    @app.post("/internal/notify")
    async def internal_notify(request: Request):
        """EX-05/GLB-12: Connection failure notification stops the entire run and records an incident."""
        _local_only(request)
        info = await request.json()
        try:
            await admin.notify_connection_failed(info.get("run") or _only_running_run(), info)
        except RunStateError as exc:
            raise HTTPException(409, str(exc)) from exc
        return JSONResponse({})

    return app


def main(argv=None) -> None:
    """ADM-01: CLI entry for Admin; the engine starts the configured MCP servers per run."""
    import uvicorn

    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=DEFAULT_PORTS["admin"])
    p.add_argument("--runs", default="runs")
    p.add_argument("--db", default="stiggen.db")
    p.add_argument("--workflow-version", "--version", choices=("4.1", "4.2", "5", "5.1", "6", "7"), default="7",
                   help="Workflow for new runs; existing runs retain their saved version")
    a = p.parse_args(argv)
    admin = Admin(a.db, a.runs, EventBroker(), ProcessEngineFactory(admin_port=a.port))
    uvicorn.run(create_app(admin, workflow_version=a.workflow_version), host="127.0.0.1", port=a.port)


if __name__ == "__main__":
    main()
