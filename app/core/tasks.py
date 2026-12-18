"""
Background tasks and lifespan management for FastAPI application.
Handles graceful startup and shutdown with background task orchestration.
"""
import asyncio
import logging
from contextlib import asynccontextmanager

from app.core.config import settings
from app.core.database import get_db

logger = logging.getLogger(__name__)


async def cleanup_expired_tokens_task(shutdown_event: asyncio.Event):
    """
    Background task to cleanup expired tokens periodically with graceful shutdown.
    Runs indefinitely until shutdown_event is set.
    """
    from app.core.auth import cleanup_expired_tokens
    
    db = get_db()
    
    while not shutdown_event.is_set():
        try:
            logger.debug("Running scheduled token cleanup...")
            cleaned_count = await cleanup_expired_tokens(db)
            if cleaned_count > 0:
                logger.info(f"Cleaned up {cleaned_count} expired tokens")
            else:
                logger.debug("No expired tokens to clean up")
        except Exception as e:
            logger.error(f"Token cleanup task error: {str(e)}", exc_info=True)
        
        # Run every N seconds, but allow graceful shutdown
        try:
            await asyncio.wait_for(
                shutdown_event.wait(),
                timeout=settings.TOKEN_CLEANUP_INTERVAL_SECONDS
            )
            # If we reach here, shutdown was signaled
            break
        except asyncio.TimeoutError:
            # Timeout means continue the loop (interval passed)
            pass
    
    logger.info("Cleanup task shutdown gracefully")


async def notification_scheduler_task(shutdown_event: asyncio.Event):
    """
    Send scheduled notification campaigns once they are due.

    Each sweep claims due campaigns with one conditional UPDATE
    (scheduled -> sending), so with several server instances each campaign is
    still sent exactly once. Sends run one after another inside the sweep.
    """
    from app.services.customer_notifications import CustomerNotifications
    from app.services.notification_service import NotificationService

    db = get_db()
    service = NotificationService(db)
    reminders = CustomerNotifications(db)
    interval = settings.NOTIFICATION_SCHEDULER_INTERVAL_SECONDS

    while not shutdown_event.is_set():
        try:
            for campaign in await service.claim_due_campaigns():
                logger.info(f"Scheduler sending campaign {campaign['id']}")
                await service.run_send(campaign)
        except Exception as e:
            logger.error(f"Notification scheduler error: {e}", exc_info=True)

        # Separate try: a reminder failure must not stop campaigns, nor the reverse.
        try:
            sent = await reminders.send_due_reminders()
            if sent:
                logger.info(f"Scheduler sent {sent} booking reminder(s)")
        except Exception as e:
            logger.error(f"Booking reminder sweep error: {e}", exc_info=True)

        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
            break
        except asyncio.TimeoutError:
            pass

    logger.info("Notification scheduler shutdown gracefully")


async def payment_sweep_task(shutdown_event: asyncio.Event):
    """
    Find payments Razorpay took that no callback or webhook completed, and
    complete or report them (audit F-01; see app/services/payment_reconciliation.py).
    """
    from app.services.payment_reconciliation import PaymentReconciler

    reconciler = PaymentReconciler(get_db())
    interval = settings.PAYMENT_SWEEP_INTERVAL_SECONDS

    while not shutdown_event.is_set():
        try:
            found = await reconciler.sweep()
            if found["recovered"] or found["attention"]:
                logger.info(
                    f"Payment sweep: {len(found['recovered'])} recovered, "
                    f"{len(found['attention'])} need attention"
                )
        except Exception as e:
            logger.error(f"Payment sweep error: {e}", exc_info=True)

        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
            break
        except asyncio.TimeoutError:
            pass

    logger.info("Payment sweep shutdown gracefully")


@asynccontextmanager
async def lifespan(app):
    """
    Application lifespan event handler for startup and shutdown tasks.
    Manages background task creation and graceful shutdown.
    """
    # Create shutdown event for graceful task termination
    shutdown_event = asyncio.Event()
    
    # Startup: Start background tasks
    logger.info("Starting background tasks")
    tasks = [asyncio.create_task(cleanup_expired_tokens_task(shutdown_event))]
    if settings.NOTIFICATION_SCHEDULER_ENABLED:
        tasks.append(asyncio.create_task(notification_scheduler_task(shutdown_event)))
    if settings.PAYMENT_SWEEP_ENABLED:
        tasks.append(asyncio.create_task(payment_sweep_task(shutdown_event)))
    logger.info("Background tasks started")
    
    yield
    
    # Shutdown: Signal tasks to stop gracefully
    logger.info("Shutting down background tasks...")
    shutdown_event.set()  # Signal the task to stop
    
    try:
        # Wait for task to finish gracefully (with timeout)
        await asyncio.wait_for(
            asyncio.gather(*tasks),
            timeout=settings.BACKGROUND_SHUTDOWN_TIMEOUT_SECONDS
        )
        logger.info("All background tasks stopped gracefully")
    except asyncio.TimeoutError:
        logger.warning("Background tasks didn't stop in time, forcing cancellation")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        logger.info("Background tasks force-cancelled")
    except Exception as e:
        logger.error(f"Error during task shutdown: {e}", exc_info=True)
