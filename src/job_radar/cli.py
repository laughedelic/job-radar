import argparse
import json
import logging
import os
import sys
from ipaddress import ip_network

from job_radar.api.client import APIError, FreehireClient
from job_radar.config import build_params, load_profile, load_searches
from job_radar.filtering.classifier import classify
from job_radar.ingestion.pipeline import ingest
from job_radar.reporting.quality import generate_report, statistics_for
from job_radar.storage.repository import Repository


def trusted_proxies(value: str) -> str:
    """Only explicitly configured addresses/networks may supply forwarded IPs."""
    networks = []
    for item in value.split(","):
        if item.strip():
            network = ip_network(item.strip(), strict=False)
            if network.prefixlen == 0:
                raise ValueError("Trusted proxies cannot include every address")
            networks.append(str(network))
    return ",".join(networks)


def parser():
    root = argparse.ArgumentParser(prog="job-radar")
    root.add_argument("--db", default=os.getenv("JOB_RADAR_DB", "data/job-radar.sqlite3"))
    root.add_argument("--search-config", default="config/searches.yaml")
    root.add_argument("--profile", default="config/profile.yaml")
    root.add_argument("--verbose", action="store_true")
    root.add_argument("--master-key-file", default=os.getenv("JOB_RADAR_MASTER_KEY_FILE", "data/master.key"))
    commands = root.add_subparsers(dest="command", required=True)
    collect = commands.add_parser("ingest")
    collect.add_argument("--search")
    collect.add_argument("--dry-run", action="store_true")
    collect.add_argument("--max-per-search", type=int)
    commands.add_parser("stats")
    report = commands.add_parser("report")
    report.add_argument("--output", default="reports/ingestion-quality.md")
    jobs = commands.add_parser("jobs")
    jobs.add_argument("--role", choices=["senior", "staff", "tech_lead", "excluded", "unknown"])
    jobs.add_argument("--relevance", choices=["relevant", "possibly_relevant", "irrelevant"])
    jobs.add_argument("--limit", type=int, default=20)
    jobs.add_argument("--json", action="store_true")
    commands.add_parser("classify")
    backup = commands.add_parser("backup")
    backup.add_argument("destination")
    serve = commands.add_parser("serve", help="Run the authenticated dashboard")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8805)
    worker = commands.add_parser("worker", help="Process queued evaluation and collection runs")
    worker.add_argument("--once", action="store_true")
    worker.add_argument("--check", action="store_true")
    account = commands.add_parser("create-user", help="Create an account; prompts securely for a password")
    account.add_argument("email")
    account.add_argument("--admin", action="store_true")
    reset = commands.add_parser("reset-password", help="Reset a local account password and revoke sessions")
    reset.add_argument("email")
    first=commands.add_parser('bootstrap-admin',help='Write a private one-time setup link before the first account exists')
    first.add_argument('email')
    first.add_argument('--origin',required=True)
    first.add_argument('--output',required=True)
    commands.add_parser("activity", help="Print whether queued or scheduled work needs the app awake (JSON, read-only)")
    commands.add_parser("provision-admin", help="Create the first administrator from JOB_RADAR_ADMIN_EMAIL/JOB_RADAR_ADMIN_PASSWORD (managed hosts)")
    bootstrap = commands.add_parser("bootstrap-test-user", help="Provision an isolated development account from a private .env")
    bootstrap.add_argument("--env-file", default=".env")
    diag = commands.add_parser("diagnose", help="Read-only system health and sanitized log summary")
    diag.add_argument("--since", default="24h")
    diag.add_argument("--trace")
    diag.add_argument("--format", choices=["json", "md"], default="json")
    diag.add_argument("--limit", type=int, default=50)
    commands.add_parser("migrate", help="Apply forward-only SQLite migrations before starting services")
    drain = commands.add_parser("drain", help="Manage cooperative maintenance/deployment worker drain")
    drain_mode = drain.add_mutually_exclusive_group()
    drain_mode.add_argument("--start", action="store_true", help="Enter drain mode without waiting")
    drain_mode.add_argument("--wait", action="store_true", help="Enter drain mode and wait for in-flight work to finish")
    drain_mode.add_argument("--cancel", action="store_true", help="Exit drain mode and resume normal processing")
    drain_mode.add_argument("--status", action="store_true", help="Print current drain and in-flight work status")
    drain.add_argument("--timeout", type=float, default=960.0, help="Max seconds to wait for in-flight work (default 960)")
    drain.add_argument("--poll", type=float, default=2.0, help="Poll interval in seconds while waiting (default 2)")
    drain.add_argument("--reason", default="release", help="Short reason recorded while draining")
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # HTTP debug logs can include details outside our control. Never log auth headers.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        if args.command=='bootstrap-admin':
            from pathlib import Path
            from job_radar.platform.store import Store
            from job_radar.platform.telegram import run_url
            origin=run_url(args.origin,'placeholder').rsplit('/runs/',1)[0]
            output=Path(args.output)
            output.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
            fd=os.open(output,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            try:
                with os.fdopen(fd,'w') as stream,Store(args.db) as store:
                    token=store.bootstrap_invite(args.email)
                    stream.write('One-time production administrator setup. Expires in 24 hours.\n\n'+origin+'/join/'+token+'\n')
                    stream.flush()
                    os.fsync(stream.fileno())
            except BaseException:
                output.unlink(missing_ok=True)
                raise
            print('Private setup link written. Open the protected output file; no development credentials were imported.')
            return 0
        if args.command == "diagnose":
            from job_radar.platform import diagnostics
            since_seconds = diagnostics.parse_since(args.since)
            if not 1 <= args.limit <= 500:
                raise ValueError("limit must be 1..500")
            conn = diagnostics.open_readonly(args.db)
            try:
                report = diagnostics.snapshot(
                    conn,
                    db_path=args.db,
                    since_seconds=since_seconds,
                    trace_id=args.trace,
                    limit=args.limit,
                )
            finally:
                conn.close()
            if args.format == "md":
                print(diagnostics.format_markdown(report), end="")
            else:
                print(json.dumps(report, indent=2, ensure_ascii=True))
            return 0
        if args.command == "activity":
            from job_radar.platform.activity import activity
            print(json.dumps(activity(args.db), ensure_ascii=True))
            return 0
        if args.command == "provision-admin":
            from job_radar.platform.provisioning import provision_admin
            email = os.getenv("JOB_RADAR_ADMIN_EMAIL", "").strip()
            if not email:
                raise ValueError("JOB_RADAR_ADMIN_EMAIL is not set")
            result = provision_admin(args.db, args.master_key_file, email,
                                     os.getenv("JOB_RADAR_ADMIN_PASSWORD") or None,
                                     os.getenv("ANTHROPIC_API_KEY") or None)
            print(json.dumps(result, ensure_ascii=True))
            return 0
        if args.command == "bootstrap-test-user":
            from job_radar.platform.development import bootstrap_test_user
            enabled = bootstrap_test_user(args.db, args.master_key_file, args.env_file)
            print("Development account provisioned." if enabled else "Development bootstrap is disabled.")
            return 0
        if args.command == "migrate":
            from job_radar.platform.store import Store
            with Store(args.db) as store:
                row = store.db.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
                version = row[0] if row else None
            print(json.dumps({"status": "ok", "schema_version": version}, ensure_ascii=True))
            return 0
        if args.command == "drain":
            from job_radar.platform import maintenance
            from job_radar.platform.store import Store
            if args.start:
                with Store(args.db) as store:
                    result = maintenance.begin_drain(store, reason=args.reason)
                print(json.dumps(result, indent=2, ensure_ascii=True))
                return 0
            if args.cancel:
                with Store(args.db) as store:
                    result = maintenance.end_drain(store)
                print(json.dumps(result, indent=2, ensure_ascii=True))
                return 0
            if args.wait:
                result = maintenance.wait_until_drained(
                    args.db,
                    timeout_seconds=args.timeout,
                    poll_seconds=args.poll,
                    reason=args.reason,
                )
                print(json.dumps(result, indent=2, ensure_ascii=True))
                return 0 if result.get("drained") else 2
            with Store(args.db) as store:
                result = maintenance.status(store)
            print(json.dumps(result, indent=2, ensure_ascii=True))
            return 0
        if args.command == "serve":
            import uvicorn
            from job_radar.web.app import create_app
            from job_radar.platform.bot import command_listener
            proxies = trusted_proxies(os.getenv("JOB_RADAR_TRUSTED_PROXIES", ""))
            app = create_app(args.db, args.master_key_file)
            with command_listener(args.db, args.master_key_file):
                uvicorn.run(
                    app,
                    host=args.host,
                    port=args.port,
                    access_log=False,
                    proxy_headers=bool(proxies),
                    forwarded_allow_ips=proxies,
                    timeout_graceful_shutdown=15,
                )
            return 0
        if args.command == "worker":
            from job_radar.platform.store import Store
            from job_radar.platform.worker import worker
            if args.check:
                import time
                with Store(args.db) as store:
                    row = store.db.execute("SELECT heartbeat FROM worker_state WHERE id=1").fetchone()
                return int(not row or time.time()-row[0] > 180)
            worker(args.db, args.master_key_file, once=args.once)
            return 0
        if args.command in {"create-user", "reset-password"}:
            import getpass
            from job_radar.platform.security import password_hash
            from job_radar.platform.store import Store
            password = getpass.getpass("Password (12+ characters): ")
            if password != getpass.getpass("Confirm password: "):
                raise ValueError("Passwords did not match")
            with Store(args.db) as store:
                if args.command == "create-user":
                    user_id=store.create_user(args.email, password, args.admin)
                    with store.transaction():
                        store.db.execute('INSERT INTO workspace_state (user_id,setup_complete) VALUES (?,0)',(user_id,))
                else:
                    row = store.db.execute("SELECT id FROM users WHERE email=?", (args.email.lower().strip(),)).fetchone()
                    if not row:
                        raise ValueError("Account not found")
                    encoded = password_hash(password)
                    with store.transaction():
                        store.db.execute("UPDATE users SET password_hash=?,password_enabled=1 WHERE id=?", (encoded, row[0]))
                        store.db.execute("DELETE FROM sessions WHERE user_id=?", (row[0],))
                        store.db.execute('DELETE FROM session_devices WHERE user_id=?',(row[0],))
            print("Account updated. Sign in through the dashboard.")
            return 0
        if args.command == "ingest":
            config = load_searches(args.search_config)
            profile = load_profile(args.profile)
            if args.max_per_search is not None:
                config.max_records_per_search = args.max_per_search
                if not 1 <= args.max_per_search <= 10000:
                    raise ValueError("max-per-search must be 1..10000")
            selected = [s for s in config.searches if not args.search or s.id == args.search]
            if not selected:
                raise ValueError(f"unknown search: {args.search}")
            if args.dry_run:
                print(json.dumps([{ "id": s.id, "params": build_params(s, config, q, country=profile.country), "max_records": s.max_records or config.max_records_per_search }
                                  for s in selected for q in s.queries], indent=2))
                return 0
            with Repository(args.db) as repo, FreehireClient(interval=config.request_interval_seconds) as client:
                runs = ingest(repo, client, config, profile, args.search)
                print(json.dumps(runs, indent=2))
                return int(any(r["status"] != "complete" for r in runs))
        with Repository(args.db) as repo:
            if args.command == "stats":
                print(json.dumps(statistics_for(repo), indent=2))
            elif args.command == "report":
                print(generate_report(repo, args.output).resolve())
            elif args.command == "jobs":
                jobs = repo.jobs(args.role)
                if args.relevance:
                    jobs = [j for j in jobs if j["relevance"] == args.relevance]
                jobs = jobs[:args.limit]
                if args.json:
                    print(json.dumps(jobs, indent=2, ensure_ascii=False))
                else:
                    for j in jobs:
                        print(f"{j['role']:10} {j['relevance']:18} {j['geography']:10} {j['company']} — {j['title']}\n  {j['original_url'] or '(no original URL)'}")
            elif args.command == "classify":
                profile = load_profile(args.profile)
                rows = [dict(r) for r in repo.db.execute("SELECT * FROM jobs")]
                with repo.transaction():
                    for row in rows:
                        repo.save_classification(row["id"], classify(row, profile))
                print(f"Classified {len(rows)} stored vacancies without API requests.")
            elif args.command == "backup":
                repo.backup(args.destination)
                print(args.destination)
        return 0
    except (APIError, ValueError, OSError) as exc:
        print(f"job-radar: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
