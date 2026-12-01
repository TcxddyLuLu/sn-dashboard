#!/usr/bin/env python3
"""Refresh open (not closed) INC/SCTASK per team member → standalone GitHub Pages site."""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import shutil
import subprocess
import time
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

SCRIPT_DIR = Path(__file__).resolve().parent
load_dotenv(SCRIPT_DIR / ".env")

log = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

CST = ZoneInfo("Asia/Shanghai")
UTC = ZoneInfo("UTC")
# Rese lake stores US/Pacific wall clock on sys_created_on (often labeled UTC in JDBC).
PACIFIC = ZoneInfo("America/Los_Angeles")
_CREATED_AT_FMTS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S.%f",
)


def _lake_created_on_to_cst(value: datetime) -> datetime:
    """Interpret lake sys_created_on wall clock as America/Los_Angeles → Asia/Shanghai."""
    if value.tzinfo is not None:
        wall = value.astimezone(UTC).replace(tzinfo=None)
    else:
        wall = value
    return wall.replace(tzinfo=PACIFIC).astimezone(CST)


def format_created_at_cst(value) -> str:
    """sys_created_on in lake → ServiceNow Asia/Shanghai display."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return _lake_created_on_to_cst(value).strftime("%Y-%m-%d %H:%M")
    if isinstance(value, date):
        return (
            datetime(value.year, value.month, value.day, tzinfo=PACIFIC)
            .astimezone(CST)
            .strftime("%Y-%m-%d %H:%M")
        )
    text = str(value).strip()
    if not text:
        return ""
    # CST wall clock from SQL date_format(..., 'yyyy-MM-dd HH:mm') — no seconds in string.
    if len(text) == 16 and text[4] == "-" and text[7] == "-" and text[10] == " ":
        try:
            datetime.strptime(text, "%Y-%m-%d %H:%M")
            return text
        except ValueError:
            pass
    if text.isdigit():
        sec = int(text[:13]) // 1000 if len(text) >= 13 else int(text)
        return datetime.fromtimestamp(sec, tz=UTC).astimezone(CST).strftime("%Y-%m-%d %H:%M")
    cleaned = text.replace("T", " ").replace("Z", "").strip()[:26]
    for fmt in _CREATED_AT_FMTS:
        width = 26 if "%f" in fmt else (19 if "%S" in fmt else 16)
        try:
            dt = datetime.strptime(cleaned[:width], fmt).replace(tzinfo=PACIFIC)
            return dt.astimezone(CST).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            continue
    return cleaned[:16]
OPEN_TICKETS_SQL = (SCRIPT_DIR / "open_tickets_query.sql").read_text(encoding="utf-8")
SNOW_LINK_BASE = (
    "https://niketech.service-now.com/now/nav/ui/classic/params/target/"
)

# Standalone site — not sn-dashboard (monthly completed tickets).
OPEN_TICKETS_REPO_DIR = Path.home() / ".sn-open-tickets-repo"
OPEN_TICKETS_REPO_URL = "https://github.com/TcxddyLuLu/sn-open-tickets.git"
OPEN_TICKETS_PAGES_URL = "https://tcxddylulu.github.io/sn-open-tickets/"
OPEN_TICKETS_LOCK_FILE = SCRIPT_DIR / ".open_tickets_refresh.lock"
OPEN_TICKETS_QUERY_TIMEOUT_SEC = int(
    os.environ.get("OPEN_TICKETS_QUERY_TIMEOUT_SEC", "900")
)
_open_tickets_lock_handle = None


def now_cst_str() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d %H:%M")


def build_sql() -> str:
    from run_dashboard import EMPLOYEE_IDS

    ids_q = ", ".join(f"'{eid}'" for eid in EMPLOYEE_IDS)
    list_inline = ", ".join(f"'{eid}'" for eid in EMPLOYEE_IDS)
    return (
        OPEN_TICKETS_SQL.replace("__EMPLOYEE_ID_LIST__", list_inline)
        .replace("__EMPLOYEE_ID_LIST_QUOTED__", ids_q)
    )


def snow_link(ticket_type: str, number: str) -> str:
    table = "incident.do" if ticket_type == "incident" else "sc_task.do"
    return f"{SNOW_LINK_BASE}{table}%3Fsysparm_query%3Dnumber%3D{number}"


def _fetch_rows_direct() -> list[dict]:
    from databricks_connect import ensure_databricks_http_path
    from databricks import sql as dbsql

    ensure_databricks_http_path(SCRIPT_DIR / ".env")
    sql = build_sql()
    log.info("Querying open incidents & tasks…")
    conn = dbsql.connect(
        server_hostname=os.environ["DATABRICKS_SERVER_HOSTNAME"],
        http_path=os.environ["DATABRICKS_HTTP_PATH"],
        access_token=os.environ["DATABRICKS_TOKEN"],
    )
    try:
        cur = conn.cursor()
        cur.execute(sql)
        cols = [d[0] for d in cur.description]
        out = []
        for row in cur.fetchall():
            rec = dict(zip(cols, row))
            tt = str(rec.get("ticket_type") or "")
            num = str(rec.get("ticket_number") or "")
            rec["snow_url"] = snow_link(tt, num) if num else ""
            rec["created_at"] = format_created_at_cst(rec.get("created_at"))
            out.append(rec)
        cur.close()
        return out
    finally:
        conn.close()


def fetch_rows() -> list[dict]:
    from databricks_connect import run_with_hard_timeout

    return run_with_hard_timeout(
        "databricks_query_worker:run_open_tickets_fetch",
        OPEN_TICKETS_QUERY_TIMEOUT_SEC,
        "open tickets query",
    )


def roster_name_by_employee_id() -> dict[str, str]:
    """Roster display name per employee_id (for JSON labels + site grouping)."""
    from run_dashboard import (
        EMPLOYEE_IDS,
        enrich_employee_name_to_id_map,
        employee_name_to_id_map,
    )

    roster_path = SCRIPT_DIR / "dashboard-roster.json"
    roster = json.loads(roster_path.read_text(encoding="utf-8"))
    name_to_id = enrich_employee_name_to_id_map(employee_name_to_id_map())
    id_to_roster: dict[str, str] = {}
    for site in roster.get("sites") or []:
        for raw in site.get("members") or []:
            roster_name = str(raw or "").strip()
            if not roster_name:
                continue
            eid = name_to_id.get(roster_name)
            if not eid:
                lower = roster_name.lower()
                for key, val in name_to_id.items():
                    if str(key).lower() == lower:
                        eid = val
                        break
            if eid:
                id_to_roster[eid] = roster_name
    return id_to_roster


def build_roster_employee_index() -> dict:
    """Maps roster member display name → employee_id for the open-tickets UI."""
    from run_dashboard import enrich_employee_name_to_id_map, employee_name_to_id_map

    roster_path = SCRIPT_DIR / "dashboard-roster.json"
    roster = json.loads(roster_path.read_text(encoding="utf-8"))
    name_to_id = enrich_employee_name_to_id_map(employee_name_to_id_map())
    roster_name_to_id: dict[str, str] = {}
    for site in roster.get("sites") or []:
        for raw in site.get("members") or []:
            roster_name = str(raw or "").strip()
            if not roster_name:
                continue
            eid = name_to_id.get(roster_name)
            if not eid:
                lower = roster_name.lower()
                for key, val in name_to_id.items():
                    if str(key).lower() == lower:
                        eid = val
                        break
            if eid:
                roster_name_to_id[roster_name] = eid
    return {"roster_name_to_id": roster_name_to_id}


def build_payload(rows: list[dict]) -> dict:
    from run_dashboard import EMPLOYEE_IDS, NAME_OVERRIDES

    roster_names = roster_name_by_employee_id()
    by_id: dict[str, list[dict]] = defaultdict(list)
    names: dict[str, str] = {}
    for row in rows:
        eid = row["employee_id"]
        names[eid] = NAME_OVERRIDES.get(eid, row.get("employee_name") or eid)
        sla_left = row.get("business_time_left")
        if sla_left is not None:
            sla_left = str(sla_left).strip() or None
        by_id[eid].append(
            {
                "ticket_number": row["ticket_number"],
                "ticket_type": row["ticket_type"],
                "state": row["state"],
                "created_at": row["created_at"],
                "short_description": (row.get("short_description") or "")[:200],
                "snow_url": row.get("snow_url") or "",
                "business_time_left": sla_left if row.get("ticket_type") == "task" else None,
            }
        )

    employees = []
    total_open = 0
    for eid in EMPLOYEE_IDS:
        tickets = sorted(
            by_id.get(eid, []),
            key=lambda t: (0 if t["ticket_type"] == "incident" else 1, t["created_at"] or ""),
        )
        inc = sum(1 for t in tickets if t["ticket_type"] == "incident")
        task = sum(1 for t in tickets if t["ticket_type"] == "task")
        total_open += len(tickets)
        display = roster_names.get(eid) or NAME_OVERRIDES.get(eid, names.get(eid, eid))
        employees.append(
            {
                "employee_id": eid,
                "employee_name": display,
                "open_incident_count": inc,
                "open_task_count": task,
                "open_total": len(tickets),
                "tickets": tickets,
            }
        )

    return {
        "updated_at": now_cst_str(),
        "total_open": total_open,
        "employees": employees,
    }


def write_outputs(payload: dict) -> Path:
    json_path = SCRIPT_DIR / "open_tickets.json"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    index_path = SCRIPT_DIR / "roster-employee-index.json"
    index_path.write_text(
        json.dumps(build_roster_employee_index(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    log.info("Wrote %s (%s open tickets)", json_path.name, payload["total_open"])
    return json_path


def _ensure_git_config_safe(repo: Path, gh_env: dict) -> None:
    from run_dashboard import _ensure_git_config

    _ensure_git_config(repo)
    gh_cfg = gh_env.get("GH_CONFIG_DIR", "")
    if not gh_cfg:
        return
    rd = str(repo)
    subprocess.run(["git", "-C", rd, "config", "credential.helper", ""], capture_output=True)
    subprocess.run(
        ["git", "-C", rd, "config", "--add", "credential.helper", f"!env GH_CONFIG_DIR={gh_cfg} gh auth git-credential"],
        capture_output=True,
    )


def _ensure_open_tickets_repo(env: dict) -> Path:
    from run_dashboard import _git_run

    repo = OPEN_TICKETS_REPO_DIR
    if not (repo / ".git").exists():
        log.info("Cloning %s …", OPEN_TICKETS_REPO_URL)
        r = subprocess.run(
            ["git", "clone", OPEN_TICKETS_REPO_URL, str(repo)],
            env=env,
            capture_output=True,
            text=True,
        )
        if r.returncode != 0:
            raise RuntimeError(f"git clone failed: {r.stderr}")
    _ensure_git_config_safe(repo, env)
    pull = _git_run(repo, ["pull", "--rebase", "--autostash"], env=env)
    if pull.returncode != 0:
        log.warning("git pull: %s", pull.stderr)
    return repo


def personal_gh_env() -> dict:
    """GH_CONFIG_DIR in paths with apostrophes breaks gh auth git-credential on macOS."""
    import os
    import tempfile

    cfg = Path(tempfile.gettempdir()) / "tcxddy-sn-gh"
    cfg.mkdir(parents=True, exist_ok=True)
    hosts_src = SCRIPT_DIR / ".gh" / "hosts.yml"
    if hosts_src.is_file():
        dest = cfg / "hosts.yml"
        if not dest.exists() or hosts_src.stat().st_mtime > dest.stat().st_mtime:
            shutil.copy2(hosts_src, dest)
    return {**os.environ, "GH_CONFIG_DIR": str(cfg)}


def is_ci_mode() -> bool:
    return os.environ.get("CI", "").lower() == "true" or os.environ.get("GITHUB_ACTIONS") == "true"


def open_tickets_pages_repo() -> Path:
    override = os.environ.get("OPEN_TICKETS_REPO", "").strip()
    if override:
        return Path(override)
    if is_ci_mode():
        ws = os.environ.get("GITHUB_WORKSPACE", "").strip()
        if ws:
            return Path(ws)
    return OPEN_TICKETS_REPO_DIR


def stage_open_tickets_publish_files(repo: Path) -> None:
    shutil.copy2(SCRIPT_DIR / "open-tickets.html", repo / "index.html")
    shutil.copy2(SCRIPT_DIR / "open-tickets-app.js", repo / "open-tickets-app.js")
    shutil.copy2(SCRIPT_DIR / "open_tickets.json", repo / "open_tickets.json")
    shutil.copy2(SCRIPT_DIR / "dashboard-roster.json", repo / "dashboard-roster.json")
    index_src = SCRIPT_DIR / "roster-employee-index.json"
    if index_src.is_file():
        shutil.copy2(index_src, repo / "roster-employee-index.json")
    else:
        (repo / "roster-employee-index.json").write_text(
            json.dumps(build_roster_employee_index(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    readme = repo / "README.md"
    if not readme.exists():
        readme.write_text(
            f"# sn-open-tickets\n\nStandalone open-ticket view: {OPEN_TICKETS_PAGES_URL}\n",
            encoding="utf-8",
        )


_PUBLISH_GIT_FILES = [
    "index.html",
    "open-tickets-app.js",
    "open_tickets.json",
    "dashboard-roster.json",
    "roster-employee-index.json",
    "README.md",
]


def push_to_github_ci() -> bool:
    from run_dashboard import GIT_NETWORK_TIMEOUT_SEC, _ci_git_pull_with_autostash

    repo = open_tickets_pages_repo()
    stage_open_tickets_publish_files(repo)
    subprocess.run(["git", "config", "user.name", "github-actions[bot]"], cwd=repo, check=True)
    subprocess.run(
        ["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "add", *_PUBLISH_GIT_FILES], cwd=repo, check=True)
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=repo).returncode == 0:
        log.info("GitHub Pages: no changes to push")
        return True
    msg = f"Update open tickets {now_cst_str()} CST"
    subprocess.run(["git", "commit", "-m", msg], cwd=repo, check=True)
    if not _ci_git_pull_with_autostash(repo):
        log.error("CI git pull failed")
        return False
    try:
        push = subprocess.run(
            ["git", "push"],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=GIT_NETWORK_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        log.error("CI git push timed out")
        return False
    if push.returncode != 0:
        log.error("CI git push failed: %s", push.stderr)
        return False
    log.info("Published: %s", OPEN_TICKETS_PAGES_URL)
    return True


def push_to_github_pages() -> bool:
    if is_ci_mode():
        return push_to_github_ci()

    from run_dashboard import _ensure_gh_user, GIT_NETWORK_TIMEOUT_SEC

    _ensure_gh_user()
    gh_env = personal_gh_env()
    _ensure_git_config_safe(OPEN_TICKETS_REPO_DIR, gh_env)

    try:
        repo = _ensure_open_tickets_repo(gh_env)
    except RuntimeError as exc:
        log.error("%s", exc)
        log.error(
            "Create repo first: gh repo create TcxddyLuLu/sn-open-tickets --public "
            "--description 'Team open INC/SC Task (standalone)'"
        )
        return False

    stage_open_tickets_publish_files(repo)

    subprocess.run(["git", "-C", str(repo), "add", *_PUBLISH_GIT_FILES], capture_output=True)
    diff = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--quiet"])
    if diff.returncode == 0:
        log.info("No changes to push")
        log.info("Site: %s", OPEN_TICKETS_PAGES_URL)
        return True

    msg = f"Update open tickets {now_cst_str()} CST"
    commit = subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", msg],
        capture_output=True,
        text=True,
        env=gh_env,
    )
    if commit.returncode != 0:
        log.error("commit failed: %s", commit.stderr)
        return False
    push = subprocess.run(
        ["git", "-C", str(repo), "push", "-u", "origin", "main"],
        capture_output=True,
        text=True,
        env=gh_env,
        timeout=GIT_NETWORK_TIMEOUT_SEC,
    )
    if push.returncode != 0:
        log.error("push failed: %s", push.stderr)
        return False
    log.info("Published: %s", OPEN_TICKETS_PAGES_URL)
    return True


def published_data_age_minutes() -> float | None:
    """Minutes since open_tickets.json updated_at on the live Pages repo."""
    path = open_tickets_pages_repo() / "open_tickets.json"
    if not path.is_file():
        path = SCRIPT_DIR / "open_tickets.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        stamp = str(data.get("updated_at") or "").strip()
        if not stamp:
            return None
        updated = datetime.strptime(stamp, "%Y-%m-%d %H:%M").replace(tzinfo=CST)
        return (datetime.now(CST) - updated).total_seconds() / 60.0
    except (json.JSONDecodeError, ValueError, OSError):
        return None


def should_skip_ci_refresh(max_age_minutes: int) -> bool:
    age = published_data_age_minutes()
    if age is None:
        return False
    if age <= max_age_minutes:
        log.info("GHA: data updated %.0f min ago — skipping (Mac may have run)", age)
        return True
    return False


def _release_open_tickets_lock() -> None:
    global _open_tickets_lock_handle
    if _open_tickets_lock_handle is None:
        return
    try:
        fcntl.flock(_open_tickets_lock_handle.fileno(), fcntl.LOCK_UN)
        _open_tickets_lock_handle.close()
    finally:
        _open_tickets_lock_handle = None


def _try_acquire_open_tickets_lock() -> bool:
    global _open_tickets_lock_handle
    try:
        OPEN_TICKETS_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        handle = open(OPEN_TICKETS_LOCK_FILE, "w")
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n{time.time():.0f}\n")
        handle.flush()
        _open_tickets_lock_handle = handle
        return True
    except OSError:
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh standalone open-tickets site")
    parser.add_argument(
        "--push",
        action="store_true",
        help=f"Push to {OPEN_TICKETS_PAGES_URL}",
    )
    parser.add_argument(
        "--ci",
        action="store_true",
        help="GitHub Actions mode (use GITHUB_WORKSPACE for Pages repo)",
    )
    parser.add_argument(
        "--skip-if-fresh",
        nargs="?",
        type=int,
        const=55,
        metavar="MINUTES",
        help="Skip Databricks query if published JSON is newer than N minutes (GHA)",
    )
    args = parser.parse_args()
    if args.ci:
        os.environ["CI"] = "true"
    if args.push and not _try_acquire_open_tickets_lock():
        log.error("Another open-tickets refresh is already running")
        return 3
    try:
        if args.skip_if_fresh is not None and should_skip_ci_refresh(args.skip_if_fresh):
            return 0
        try:
            payload = build_payload(fetch_rows())
        except Exception as exc:
            log.error("Query failed: %s", exc)
            return 1
        write_outputs(payload)
        if args.push:
            return 0 if push_to_github_pages() else 2
        return 0
    finally:
        if args.push:
            _release_open_tickets_lock()


if __name__ == "__main__":
    raise SystemExit(main())