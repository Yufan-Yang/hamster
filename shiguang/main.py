"""Process entry points: the web page, the worker, a job, a task."""
import threading
import time
import os

from . import migrations, board, channels, heal, live_calibration, live_editorial, live_recorder, pipeline, search, telegram, trash, usage, web
from .core import (DOWNLOAD_WORKERS, LIVE_ARCHIVE_ONLY, EXTERNAL_PORT, INCOMPLETE, NOTE_MAX_UPLOAD, PORT, TG_TOKEN, app, finishing_threads, init_db, listen_bell)
__import__(__package__ + '.playback_cache')  # register task in every process


def main_web():
    init_db()
    web.setup_app()
    listen_bell("web")
    web.ensure_admin()
    heal.db_watch("web")
    from . import search_index
    search_index.start_background()
    from . import media_probe_jobs
    media_probe_jobs.start_background()
    if not LIVE_ARCHIVE_ONLY:
        threading.Thread(target=live_calibration.progress_cache_loop, daemon=True).start()
    if (search.CLIP_DIR / "text.onnx").exists():
        threading.Thread(target=search.clip_text, args=("拾光",), daemon=True).start()  # first search needn't wait for it
    from waitress import serve
    serve(app, listen=f"0.0.0.0:{PORT} 127.0.0.1:{EXTERNAL_PORT}", threads=16, channel_timeout=300,
          ident="shiguang", max_request_body_size=NOTE_MAX_UPLOAD, trusted_proxy="127.0.0.1", trusted_proxy_count=1,
          trusted_proxy_headers="x-forwarded-for", clear_untrusted_proxy_headers=True)


def main_worker():
    started = time.monotonic()

    def log_startup(phase):
        print(f'worker_startup phase={phase} elapsed_seconds={time.monotonic() - started:.1f}', flush=True)

    log_startup('database_open_and_download_recovery')
    init_db(reset=True)
    log_startup('database_ready')
    web.setup_app()
    listen_bell("worker")
    from . import file_browser
    file_browser.start_background()
    INCOMPLETE.mkdir(parents=True, exist_ok=True)
    heal.db_watch("worker")
    threading.Thread(target=heal.release_failure_loop, daemon=True).start()
    from . import search_index
    search_index.start_background()
    for _ in range(DOWNLOAD_WORKERS):
        threading.Thread(target=pipeline.worker_loop, daemon=True).start()
    log_startup('download_threads_started')
    from . import browse_index
    browse_index.start_background()
    from . import library_facts
    library_facts.start_background()
    from . import media_probe_jobs
    media_probe_jobs.start_background()
    from . import resource_budget
    resource_budget.start_background()
    threading.Thread(target=pipeline.sweep_loop, daemon=True).start()
    threading.Thread(target=channels.sub_loop, daemon=True).start()
    from . import native_series
    threading.Thread(target=native_series.loop, daemon=True).start()
    threading.Thread(target=trash.cleanup_loop, daemon=True).start()
    threading.Thread(target=board.now_loop, daemon=True).start()
    log_startup('post_upgrade_jobs')
    migrations.run_once_jobs()  # data jobs after an upgrade (each once)
    log_startup('recover_notes_and_schedule_reindex')
    board.publish_pending_notes()
    board.reindex_old_model()
    threading.Thread(target=board.light_loop, daemon=True).start()
    threading.Thread(target=board.light_loop, args=("ai",), daemon=True).start()
    threading.Thread(target=board.light_loop, args=("ai-quick",), daemon=True).start()
    if not LIVE_ARCHIVE_ONLY:
        threading.Thread(target=board.light_loop, args=("publish",), daemon=True).start()
        threading.Thread(target=board.light_loop, args=("live-io",), daemon=True).start()
        threading.Thread(target=board.light_loop, args=("live-search",), daemon=True).start()
    from . import steward
    threading.Thread(target=board.light_loop, args=('goals',), daemon=True).start()
    threading.Thread(target=board.light_loop, args=('steward',), daemon=True).start()
    threading.Thread(target=steward.loop, daemon=True).start()
    if not LIVE_ARCHIVE_ONLY:
        threading.Thread(target=live_editorial.cleanup_loop, daemon=True).start()
        if os.environ.get('GRABBER_RECORDER_SEPARATE') != '1':
            threading.Thread(target=live_recorder.loop, daemon=True).start()
    threading.Thread(target=board.heavy_loop, daemon=True).start()
    log_startup('cpu_thread_started')
    threading.Thread(target=usage.traffic_loop, daemon=True).start()
    if TG_TOKEN:
        threading.Thread(target=telegram.tg_loop, daemon=True).start()
        threading.Thread(target=telegram.tg_progress_loop, daemon=True).start()
    while True:
        time.sleep(3600)


def main_run_job(job_id):
    init_db()
    web.setup_app()
    pipeline.run_job(job_id)
    # finishing touches run in threads: let them complete (at most 10 minutes in all). Only our own threads:
    # libraries leave pool threads around that never end, and waiting on each of those kept the process for an hour
    deadline = time.time() + 600
    for t in finishing_threads:
        t.join(timeout=max(0, deadline - time.time()))


def main_recorder():
    if LIVE_ARCHIVE_ONLY:
        return
    init_db()
    web.setup_app()
    listen_bell('recorder')
    live_recorder.loop(wait_for_lock=True)


def main(argv):
    """grabber.py [web | worker | recorder | run-job N | task N WORKER]"""
    mode = argv[1] if len(argv) > 1 else "web"
    if mode == "worker":
        main_worker()
    elif mode == 'recorder':
        main_recorder()
    elif mode == "run-job":
        main_run_job(int(argv[2]))
    elif mode == "task":
        init_db()
        board.run_task_process(int(argv[2]), argv[3] if len(argv) > 3 else board.PI_WORKERS["cpu"])
    else:
        main_web()
