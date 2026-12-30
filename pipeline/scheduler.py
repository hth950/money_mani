"""APScheduler setup for periodic pipeline runs."""

import gc
import logging
import os

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger

from pipeline.runner import PipelineRunner
from utils.config_loader import load_config
from web.services.monitor_service import get_realtime_policy
from web.services.scan_service import ScanService

logger = logging.getLogger("money_mani.pipeline.scheduler")


def _web_base_url() -> str:
    """Return the configured local web API base URL."""
    override = os.getenv("MONEY_MANI_WEB_BASE_URL", "").strip()
    if override:
        return override.rstrip("/")
    web_cfg = load_config().get("web", {})
    return str(web_cfg.get("base_url", "http://localhost:31234")).rstrip("/")


def _internal_request_headers() -> dict[str, str]:
    """Build internal-control headers without logging the shared secret."""
    token = os.getenv("MONEY_MANI_INTERNAL_TOKEN", "").strip()
    if not token:
        return {}
    return {"X-Money-Mani-Internal-Token": token}


def _run_daily_scan():
    """Job: daily morning scan."""
    try:
        logger.info("=== Daily Scan Job Started ===")
        result = ScanService().run_scan()
        logger.info(f"Daily scan result: {result}")
    except Exception as e:
        logger.error(f"Daily scan job failed: {e}", exc_info=True)
    finally:
        gc.collect()


def _refresh_selection_labels():
    from web.services.decision_label_service import DecisionLabelService

    service = DecisionLabelService()
    for update in (service.label_pending, service.label_shadow_pending):
        try:
            logger.info("Selection label refresh %s: %s", update.__name__, update(limit=200))
        except Exception:
            logger.exception("Selection label refresh failed for %s", update.__name__)


def _swing_tick(market, group):
    from pipeline.swing_clock import tick
    result = tick(market, group)
    if group == "holdings" and result is not None:
        # Use the existing claimed exchange slot, after the strategy/paper job commits.
        # Never include real balances in public job results or alerts.
        try:
            from web.services.portfolio_service import PortfolioService
            PortfolioService().refresh((market,))
        except Exception:
            logger.warning("Owner account refresh unavailable for %s", market)
    return result


def _run_rescore():
    """통합 재스코어링: 모든 지표 최신 캐시로 전 종목 재계산."""
    try:
        from pipeline.rescore import run_rescore
        updated = run_rescore()
        if updated > 0:
            logger.info(f"Rescore: {updated} tickers updated")
    except Exception as e:
        logger.error(f"Rescore failed: {e}")
    finally:
        # This scheduler wrapper is the single paper refresh boundary for all
        # standalone, intel-triggered, and flow-triggered rescore jobs.  Keep
        # run_rescore() itself free of refresh calls to avoid double execution.
        _refresh_paper_positions_after_rescore()
        gc.collect()


def _refresh_paper_positions_after_rescore():
    """Best-effort paper position refresh after a scheduled rescore."""
    try:
        from web.services.paper_trading_service import PaperTradingService

        result = PaperTradingService().refresh_open_positions(
            refresh_source="scheduled"
        )
        logger.info("Paper positions refreshed after rescore: %s", result)
        return result
    except Exception as e:
        # Paper refresh must not alter the legacy rescore job's failure or
        # completion behavior.
        logger.error("Paper position refresh after rescore failed: %s", e)
        return None


def _start_monitor(market_filter: str = None):
    """Job: auto-start realtime monitor via web API (force restart)."""
    policy = get_realtime_policy()
    if not policy["enabled"]:
        logger.warning(
            "Monitor auto-start disabled: %s", policy["disabled_reason"]
        )
        return {"status": "disabled", **policy}

    import requests
    try:
        base_url = _web_base_url()
        # Stop first if running
        requests.post(
            f"{base_url}/api/monitor/stop",
            headers=_internal_request_headers(),
            timeout=5,
        )
        import time
        time.sleep(1)
        # Start
        params = {}
        if market_filter:
            params["market_filter"] = market_filter
        resp = requests.post(f"{base_url}/api/monitor/start",
                             params=params,
                             headers=_internal_request_headers(),
                             timeout=10)
        result = resp.json()
        logger.info(f"Monitor auto-start: {result}")
        return result
    except Exception as e:
        logger.error(f"Monitor auto-start failed: {e}", exc_info=True)
        return {"status": "error", "error": str(e)}


def _stop_monitor():
    """Job: auto-stop realtime monitor via web API."""
    import requests
    try:
        resp = requests.post(
            f"{_web_base_url()}/api/monitor/stop",
            headers=_internal_request_headers(),
            timeout=5,
        )
        logger.info(f"Monitor auto-stop: {resp.json()}")
    except Exception as e:
        logger.error(f"Monitor auto-stop failed: {e}", exc_info=True)


def _run_research_refresh():
    """Existing weekly research stays separate from prospective observations."""
    from pipeline.swing_controls import paused
    if paused("research"):
        return
    try:
        logger.info("=== Research Refresh Job Started ===")
        runner = PipelineRunner()
        result = runner.run_full()
        logger.info(f"Research refresh result: {result}")
    except Exception as e:
        logger.error(f"Research refresh job failed: {e}", exc_info=True)
    finally:
        gc.collect()


def _reset_dart_counter():
    """Job: DART daily counter reset at midnight."""
    try:
        from scoring.dart_fundamental import reset_dart_counter
        reset_dart_counter()
        logger.info("DART daily counter reset")
    except Exception as e:
        logger.error(f"DART counter reset failed: {e}")


def start_scheduler():
    """Start the APScheduler with configured jobs."""
    config = load_config()
    sched_cfg = config.get("schedule", {})
    tz = "Asia/Seoul"

    job_defaults = {"coalesce": True, "max_instances": 1, "misfire_grace_time": 300}
    scheduler = BlockingScheduler(job_defaults=job_defaults)

    # Independent workers ensure slow optional feeds cannot delay the freeze
    # or the open-position checks. SQLite leases survive scheduler restarts.
    from pipeline.swing_clock import GROUPS
    for market in ("KRX", "US"):
        for group in GROUPS:
            scheduler.add_job(
                _swing_tick, CronTrigger(minute="*", second=0, timezone="UTC"),
                id=f"swing_{market.lower()}_{group}", name=f"Swing {market} {group}",
                kwargs={"market": market, "group": group},
            )
    # Complete older label cohorts in their original ledger only.
    scheduler.add_job(_refresh_selection_labels, CronTrigger(hour=7, minute=10, timezone=tz),
                      id="selection_labels", name="Finish archived decision labels")

    # Realtime monitor auto-start/stop. Start jobs are not registered while
    # the fail-closed switch is active; stop jobs remain available so an
    # already-running legacy monitor can still be shut down.
    monitor_policy = get_realtime_policy(config)
    if monitor_policy["enabled"]:
        scheduler.add_job(
            _start_monitor,
            CronTrigger(minute="50", hour="8", day_of_week="mon-fri", timezone=tz),
            id="monitor_krx_start",
            name="Monitor KRX Auto-Start",
            kwargs={"market_filter": None},  # Start for all markets
        )
    else:
        logger.warning(
            "Realtime monitor auto-start jobs disabled: %s",
            monitor_policy["disabled_reason"],
        )
    scheduler.add_job(
        _stop_monitor,
        CronTrigger(minute="35", hour="15", day_of_week="mon-fri", timezone=tz),
        id="monitor_krx_stop",
        name="Monitor KRX Auto-Stop",
    )
    logger.info("Scheduled monitor auto-stop: 15:35 KST (weekdays)")

    # US: 22:50 start -> 06:05 stop (Mon-Fri start, Tue-Sat stop)
    if monitor_policy["enabled"]:
        scheduler.add_job(
            _start_monitor,
            CronTrigger(minute="50", hour="22", day_of_week="mon-fri", timezone=tz),
            id="monitor_us_start",
            name="Monitor US Auto-Start",
            kwargs={"market_filter": None},
        )
    scheduler.add_job(
        _stop_monitor,
        CronTrigger(minute="5", hour="6", day_of_week="tue-sat", timezone=tz),
        id="monitor_us_stop",
        name="Monitor US Auto-Stop",
    )
    logger.info("Scheduled monitor auto-stop: 06:05 KST (US hours)")

    # Research refresh job (weekly)
    research_cfg = sched_cfg.get("research_refresh", {})
    if research_cfg.get("cron") and research_cfg.get("enabled", True) is not False:
        parts = research_cfg["cron"].split()
        tz_r = research_cfg.get("timezone", tz)
        trigger = CronTrigger(
            minute=parts[0], hour=parts[1], day=parts[2],
            month=parts[3], day_of_week=parts[4], timezone=tz_r
        )
        scheduler.add_job(_run_research_refresh, trigger, id="research_refresh", name="Research Refresh")
        logger.info(f"Scheduled research refresh: {research_cfg['cron']} ({tz_r})")

    # DART counter reset (매일 00:05 KST)
    scheduler.add_job(
        _reset_dart_counter,
        CronTrigger(minute="5", hour="0", timezone=tz),
        id="dart_counter_reset",
        name="DART Daily Counter Reset",
    )
    logger.info("Scheduled DART counter reset: 00:05 KST (daily)")

    # On startup: if currently within market hours, auto-start monitor
    _auto_start_monitor_if_market_open()

    logger.info("Starting scheduler... (Ctrl+C to stop)")
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        logger.info("Scheduler stopped.")


def _auto_start_monitor_if_market_open():
    """If scheduler starts during market hours, immediately start the monitor."""
    policy = get_realtime_policy()
    if not policy["enabled"]:
        logger.warning(
            "Startup monitor auto-start disabled: %s", policy["disabled_reason"]
        )
        return {"status": "disabled", **policy}

    from datetime import datetime
    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo("Asia/Seoul"))
    hour = now.hour
    weekday = now.weekday()  # 0=Mon, 6=Sun

    should_start = False

    # KRX hours: 08:50-15:35 KST, Mon-Fri
    if weekday < 5 and ((hour == 8 and now.minute >= 50) or (9 <= hour <= 14) or (hour == 15 and now.minute <= 35)):
        should_start = True
        logger.info(f"Startup during KRX hours ({now.strftime('%H:%M')} KST)")

    # US hours: 22:50-06:05 KST
    # Mon-Fri 22:50+ or Tue-Sat 00:00-06:05
    if weekday < 5 and hour >= 22 and now.minute >= 50:
        should_start = True
        logger.info(f"Startup during US hours ({now.strftime('%H:%M')} KST)")
    elif weekday > 0 and weekday <= 5 and (hour < 6 or (hour == 6 and now.minute <= 5)):
        should_start = True
        logger.info(f"Startup during US hours ({now.strftime('%H:%M')} KST)")

    if should_start:
        import threading
        threading.Timer(5.0, _start_monitor).start()
        logger.info("Monitor auto-start scheduled in 5 seconds")
        return {"status": "scheduled", "enabled": True, "disabled_reason": None}

    return {"status": "outside_market_hours", "enabled": True, "disabled_reason": None}
