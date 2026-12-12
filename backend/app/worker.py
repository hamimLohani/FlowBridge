import os
import asyncio
import logging
from datetime import datetime, timezone
from uuid import UUID

from celery import Celery
from sqlalchemy import or_, select, update

from app.contracts import ErrorCode, ExecutionStatus, NodeRunStatus, NodeType, TriggerPayload, TriggerType, due_slot, parse_workflow
from app.database import ExecutionRecord, NodeRunRecord, SessionLocal, WorkflowRecord
from app.engine import WorkflowEngine
from app.credentials import DatabaseCredentialStore

logger = logging.getLogger("flowbridge.worker")

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

celery_app = Celery(
    "flowbridge",
    broker=REDIS_URL,
)
celery_app.conf.update(
    task_default_queue="flowbridge",
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    beat_schedule={
        "dispatch-due-schedules": {
            "task": "app.worker.dispatch_due_schedules",
            "schedule": 30.0,
        }
    },
)


def _is_execution_cancelled(execution_id: UUID, user_id: UUID) -> bool:
    try:
        with SessionLocal() as db:
            status = db.scalar(
                select(ExecutionRecord.status).where(
                    ExecutionRecord.id == execution_id,
                    ExecutionRecord.user_id == user_id,
                )
            )
            return status == ExecutionStatus.CANCELLED.value
    except Exception:
        return False


def _notify_execution_finished(execution_id: str) -> None:
    try:
        import redis

        client = redis.Redis.from_url(REDIS_URL, socket_connect_timeout=1, socket_timeout=1)
        try:
            client.publish(f"flowbridge:exec:{execution_id}", "done")
        finally:
            client.close()
    except Exception:
        pass


@celery_app.task(name="app.worker.run_execution")
def run_execution(execution_id: str, user_id: str) -> dict[str, str]:
    workflow = None
    try:
        parsed_id = UUID(execution_id)
        parsed_user_id = UUID(user_id)
    except ValueError:
        logger.error("Ignoring execution task with invalid execution or user UUID")
        return {"status": "invalid"}

    with SessionLocal() as db:
        execution = db.scalar(
            update(ExecutionRecord)
            .where(
                ExecutionRecord.id == parsed_id,
                ExecutionRecord.user_id == parsed_user_id,
                ExecutionRecord.status == "queued",
            )
            .values(status="running", started_at=datetime.now(timezone.utc))
            .returning(ExecutionRecord)
        )
        if execution is None:
            return {"status": "ignored"}
        definition = execution.definition_snapshot
        trigger_payload = execution.trigger_payload
        workflow_id = str(execution.workflow_id)
        user_id = str(execution.user_id)
        db.commit()

    _notify_execution_finished(execution_id)

    webhook_response = None
    node_durations: dict[str, int] = {}
    try:
        workflow = parse_workflow(definition)
        run_timeout = max(1, int(os.getenv("FLOWBRIDGE_RUN_TIMEOUT_SECONDS", "3600")))
        run_result = asyncio.run(asyncio.wait_for(
            WorkflowEngine().run(
                workflow,
                TriggerPayload.model_validate(trigger_payload),
                execution_id=execution_id,
                workflow_id=workflow_id,
                user_id=user_id,
                credentials=DatabaseCredentialStore(user_id),
                should_cancel=lambda: _is_execution_cancelled(parsed_id, parsed_user_id),
            ),
            timeout=run_timeout,
        ))
        final_status = run_result.status.value
        node_results = run_result.node_results
        attempt_results = run_result.attempt_results
        node_inputs = run_result.node_inputs
        node_statuses = run_result.node_statuses
        node_durations = run_result.node_durations
        webhook_response = run_result.webhook_response
    except asyncio.TimeoutError:
        logger.error("Execution %s exceeded its %ss run timeout", execution_id, run_timeout)
        final_status = ExecutionStatus.FAILED.value
        node_results = {}
        attempt_results = {}
        node_inputs = {}
        node_statuses = {}
        execution_error = {
            "code": ErrorCode.TIMEOUT.value,
            "message": f"execution exceeded its {run_timeout}s timeout",
            "retryable": False,
            "details": {},
        }
    except Exception:
        logger.exception("Execution %s failed before the engine returned a result", execution_id)
        final_status = ExecutionStatus.FAILED.value
        node_results = {}
        attempt_results = {}
        node_inputs = {}
        node_statuses = {}
        execution_error = {
            "code": ErrorCode.INTERNAL.value,
            "message": "execution failed unexpectedly",
            "retryable": False,
            "details": {},
        }
    else:
        failed_node = next(
            (
                node_result
                for node_result in node_results.values()
                if node_result.status == "failed"
            ),
            None,
        )
        execution_error = (
            failed_node.error.model_dump(mode="json")
            if final_status == ExecutionStatus.FAILED.value and failed_node and failed_node.error
            else None
        )

    node_by_id = {node.id: node for node in workflow.nodes} if workflow is not None else {}
    with SessionLocal() as db:
        execution_record = db.scalar(
            select(ExecutionRecord).where(
                ExecutionRecord.id == parsed_id,
                ExecutionRecord.user_id == parsed_user_id,
            )
        )
        if execution_record is None:
            logger.error("Execution %s disappeared while running", execution_id)
            return {"status": "missing"}

        finished_at = datetime.now(timezone.utc)
        for node_id, node in node_by_id.items():
            status = node_statuses.get(node_id, NodeRunStatus.SKIPPED)
            input_envelope = node_inputs.get(node_id)
            input_data = input_envelope.model_dump(mode="json") if input_envelope else None
            node_attempts = attempt_results.get(node_id, [])
            if not node_attempts:
                db.add(
                    NodeRunRecord(
                        execution_id=parsed_id,
                        node_id=node.id,
                        node_type=node.type.value,
                        node_name=node.name,
                        attempt=1,
                        status=status.value,
                        input_data=input_data,
                    )
                )
                continue
            for attempt, node_result in enumerate(node_attempts, start=1):
                db.add(
                    NodeRunRecord(
                        execution_id=parsed_id,
                        node_id=node.id,
                        node_type=node.type.value,
                        node_name=node.name,
                        attempt=attempt,
                        status=(
                            NodeRunStatus.SUCCESS.value
                            if node_result.status == "success"
                            else NodeRunStatus.FAILED.value
                        ),
                        input_data=input_data,
                        output_data=(
                            {
                                handle: envelope.model_dump(mode="json")
                                for handle, envelope in node_result.outputs.items()
                            }
                            if node_result.status == "success"
                            else None
                        ),
                        error=(
                            node_result.error.model_dump(mode="json")
                            if node_result.error is not None
                            else None
                        ),
                        duration_ms=(
                            node_durations.get(node.id)
                            if attempt == len(node_attempts)
                            else None
                        ),
                    )
                )

        if execution_record.status == ExecutionStatus.CANCELLED.value:
            final_status = ExecutionStatus.CANCELLED.value
            execution_record.webhook_response = None
            if execution_record.finished_at is None:
                execution_record.finished_at = finished_at
        else:
            execution_record.status = final_status
            execution_record.error = execution_error
            execution_record.webhook_response = webhook_response
            execution_record.finished_at = finished_at
        db.commit()

    _notify_execution_finished(execution_id)
    return {"status": final_status}


@celery_app.task(name="app.worker.dispatch_due_schedules")
def dispatch_due_schedules(now_iso: str | None = None) -> dict[str, int]:
    now = datetime.fromisoformat(now_iso) if now_iso else datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    dispatched = 0
    with SessionLocal() as db:
        workflows = db.scalars(
            select(WorkflowRecord).where(WorkflowRecord.is_active.is_(True))
        ).all()
        for record in workflows:
            try:
                workflow = parse_workflow(record.definition)
            except Exception:
                logger.warning("Skipping invalid scheduled workflow %s", record.id)
                continue
            trigger = next(
                (node for node in workflow.nodes if node.type == NodeType.SCHEDULE),
                None,
            )
            if trigger is None:
                continue
            cron_expr = trigger.params.get("cron", "*/5 * * * *")
            tz_name = trigger.params.get("timezone", "UTC")
            try:
                slot = due_slot(cron_expr, tz_name, now=now)
            except ValueError:
                logger.warning("Invalid cron/timezone on workflow %s", record.id)
                continue
            if slot is None:
                continue
            if record.last_scheduled_at is not None and record.last_scheduled_at >= slot:
                continue

            claimed_id = db.scalar(
                update(WorkflowRecord)
                .where(
                    WorkflowRecord.id == record.id,
                    WorkflowRecord.is_active.is_(True),
                    or_(
                        WorkflowRecord.last_scheduled_at.is_(None),
                        WorkflowRecord.last_scheduled_at < slot,
                    ),
                )
                .values(last_scheduled_at=slot)
                .returning(WorkflowRecord.id)
            )
            if claimed_id is None:
                db.rollback()
                continue

            sample = trigger.params.get("sample_data", {})
            extra = sample if isinstance(sample, dict) else {}
            trigger_payload = TriggerPayload(
                type=TriggerType.SCHEDULE,
                data={
                    **extra,
                    "scheduled_at": slot.isoformat(),
                    "cron": cron_expr,
                    "timezone": tz_name,
                },
            )
            execution = ExecutionRecord(
                workflow_id=record.id,
                user_id=record.user_id,
                status="queued",
                trigger_type=TriggerType.SCHEDULE.value,
                trigger_payload=trigger_payload.model_dump(mode="json"),
                definition_snapshot=workflow.model_dump(mode="json"),
            )
            db.add(execution)
            db.commit()
            db.refresh(execution)

            try:
                task = celery_app.send_task(
                    "app.worker.run_execution",
                    args=[str(execution.id), str(record.user_id)],
                )
                task_id = getattr(task, "id", None)
                if isinstance(task_id, str):
                    execution.celery_task_id = task_id
                    db.commit()
                dispatched += 1
            except Exception:
                logger.exception("Could not enqueue scheduled execution %s", execution.id)
                execution.status = ExecutionStatus.FAILED.value
                execution.error = {
                    "code": ErrorCode.INTERNAL.value,
                    "message": "scheduled execution could not be queued",
                    "retryable": False,
                    "details": {},
                }
                execution.finished_at = datetime.now(timezone.utc)
                db.commit()
    return {"dispatched": dispatched}
