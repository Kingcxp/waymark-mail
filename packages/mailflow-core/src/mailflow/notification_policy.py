"""Existing notification switches, quiet windows and truthful delivery deferral."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, time, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo

from mailflow.domain import ComponentKind, MailRecord, Urgency
from mailflow.errors import error_code
from mailflow.notifications import connection_configured, format_mail, option_enabled, targets_of
from mailflow.permissions import require_admin

if TYPE_CHECKING:
    from mailflow.config import GeneralConfig
    from mailflow.runtime import MailFlowRuntime
    from mailflow.service import MailFlowService


def in_quiet_hours(config: GeneralConfig, now: datetime | None = None) -> bool:
    if not config.quiet_enabled:
        return False
    clock = (now or datetime.now(UTC)).astimezone(ZoneInfo(config.timezone)).time()
    start, end = time.fromisoformat(config.quiet_start), time.fromisoformat(config.quiet_end)
    return start <= clock < end if start < end else clock >= start or clock < end


def channel_states(service: MailFlowService) -> list[dict[str, Any]]:
    """Configuration and loaded capability, without claiming a successful delivery."""
    general = service.config.general
    loaded = {
        config.notifier_id: plugin for plugin, config in service.runtime.notification_channels()
    }
    rows: list[dict[str, Any]] = []
    chat_providers = {"onebot", "telegram", "openwechat", "wechatpadpro", "whatsapp"}
    for config in service.config.notifiers:
        plugin = loaded.get(config.notifier_id)
        targets = targets_of(config)
        reason = ""
        if not config.enabled:
            reason = service.t("experience.channel_disabled")
        elif plugin is None:
            reason = service.t("experience.channel_not_loaded")
        elif config.provider in chat_providers and not connection_configured(config):
            reason = service.t("experience.delivery_incomplete")
        elif config.provider in chat_providers | {"smtp"} and not targets:
            reason = service.t("experience.channel_no_targets")
        elif config.provider not in chat_providers and any(
            field.required
            and not (
                config.options.get(field.field_id, field.default)
                if field.into_options
                else getattr(config, field.field_id, field.default)
            )
            for field in service.registry.form_fields(ComponentKind.NOTIFIER, config.provider)
        ):
            reason = service.t("experience.delivery_incomplete")
        row: dict[str, Any] = {
            "id": config.notifier_id,
            "provider": config.provider,
            "enabled": config.enabled,
            "urgency": config.minimum_urgency.value,
            "targets": targets,
            "connection": reason or service.t("experience.delivery_unverified"),
        }
        for name, switch, method in (
            ("mail", "mail_notifications", "notify"),
            ("tasks", "task_reminders", "push_text"),
        ):
            problem = reason
            if not problem and not getattr(general, switch):
                problem = service.t("experience.global_disabled")
            if not problem and not option_enabled(config.options, switch):
                problem = service.t("experience.channel_disabled")
            if not problem and not callable(getattr(plugin, method, None)):
                problem = service.t("experience.channel_unsupported")
            row[name] = not problem
            row["reason" if name == "mail" else "task_reason"] = problem
        rows.append(row)
    return rows


async def preferences(service: MailFlowService, values: dict[str, Any]) -> dict[str, Any]:
    if values:
        require_admin(service.t)
        updated = service.config.model_copy(deep=True)
        preset = values.get("preset")
        if preset in {"instant", "important", "tasks"}:
            updated.general.mail_notifications = preset != "tasks"
            updated.general.task_reminders = True
            updated.general.daily_digest = False
            updated.general.hourly_summary = False
            for channel in updated.notifiers:
                channel.minimum_urgency = Urgency.IMPORTANT if preset == "important" else Urgency.AD
                channel.options.update(
                    mail_notifications=preset != "tasks",
                    task_reminders=True,
                    daily_digest=False,
                    hourly_summary=False,
                )
        for name in ("quiet_enabled", "quiet_start", "quiet_end"):
            if name in values:
                setattr(updated.general, name, values[name])
        # Revalidate time input without changing credentials, subscriptions or gateways.
        updated = type(updated).model_validate(updated.model_dump())
        previous = service.config
        await service._persist_config(updated, "general.notifications")  # pyright: ignore[reportPrivateUsage]
        if previous.notifiers != updated.notifiers:
            await service._rebuild_notifiers()  # pyright: ignore[reportPrivateUsage]
        if preset in {"instant", "important", "tasks", "custom"}:
            await service.storage.set_preference("notifications.preset", str(preset))
    general = service.config.general
    switches = (
        general.mail_notifications,
        general.task_reminders,
        general.daily_digest,
        general.hourly_summary,
    )
    preset = await service.storage.get_preference("notifications.preset") or "custom"
    if preset != "custom" and (
        switches != (preset != "tasks", True, False, False)
        or any(
            n.minimum_urgency != (Urgency.IMPORTANT if preset == "important" else Urgency.AD)
            or option_enabled(n.options, "mail_notifications") != (preset != "tasks")
            or not option_enabled(n.options, "task_reminders")
            or option_enabled(n.options, "daily_digest")
            or option_enabled(n.options, "hourly_summary")
            for n in service.config.notifiers
        )
    ):
        preset = "custom"
    return {
        "preset": preset,
        "quiet_enabled": general.quiet_enabled,
        "quiet_start": general.quiet_start,
        "quiet_end": general.quiet_end,
        "quiet_now": in_quiet_hours(general),
        "channels": channel_states(service),
    }


async def defer_mail(runtime: MailFlowRuntime, record: MailRecord) -> None:
    storage = runtime.storage
    rows = json.loads(await storage.get_preference("notifications.deferred") or "[]")
    if record.record_id not in rows:
        rows.append(record.record_id)
        await storage.set_preference("notifications.deferred", json.dumps(rows))


async def flush_mail(runtime: MailFlowRuntime) -> None:
    """Per-mail destination receipts let partial batches retry without resending successes."""
    storage = runtime.storage
    rows: list[str] = json.loads(await storage.get_preference("notifications.deferred") or "[]")
    if not rows:
        return
    retained: set[str] = set()
    failed = await runtime.deliveries.read()
    records = [
        r
        for ident in rows
        if (r := await storage.get_mail(ident)) is not None and not r.is_read and not r.archived
    ]
    for notifier, config in runtime.notification_channels():
        if (
            not config.enabled
            or not runtime.config.general.mail_notifications
            or not option_enabled(config.options, "mail_notifications")
        ):
            continue
        eligible = [r for r in records if r.effective_urgency.rank >= config.minimum_urgency.rank]
        if not callable(getattr(notifier, "push_text", None)):
            for record in eligible:
                await runtime._notify_unlocked(record, only=config.notifier_id)  # pyright: ignore[reportPrivateUsage]
                if not await storage.get_preference(
                    f"mail.delivery.{record.record_id}.{config.notifier_id}"
                ):
                    retained.add(record.record_id)
            continue
        targets = targets_of(config)
        if not targets and config.options.get("excluded_targets"):
            continue
        for target in (
            targets if targets and callable(getattr(notifier, "push_to_target", None)) else [None]
        ):
            identity = hashlib.sha256(f"{config.notifier_id}|{target or ''}".encode()).hexdigest()[
                :24
            ]
            keys = {
                r.record_id: f"mail.delivery.{r.record_id}.{config.notifier_id}"
                + (f".delivered.{identity}" if target is not None else "")
                for r in eligible
            }
            pending = [r for r in eligible if not await storage.get_preference(keys[r.record_id])]
            if not pending:
                continue
            previous = next(
                (
                    r
                    for r in failed.values()
                    if r.get("kind") == "deferred"
                    and r.get("channel") == config.notifier_id
                    and r.get("target") == (target or "")
                ),
                None,
            )
            if previous:
                frozen = set(previous["record_ids"])
                retained.update(r.record_id for r in pending if r.record_id not in frozen)
                pending = [r for r in pending if r.record_id in frozen]
                if not pending:
                    await runtime.deliveries.update(previous["delivery_id"], None)
                    continue
            receipt = (
                "deferred."
                + identity
                + "."
                + hashlib.sha256("|".join(r.record_id for r in pending).encode()).hexdigest()[:16]
            )
            text = (
                runtime.translate("experience.deferred_mail", count=len(pending))
                + "\n\n"
                + "\n\n".join(format_mail(r, runtime.translate) for r in pending)
            )
            try:
                await runtime._send_content(  # pyright: ignore[reportPrivateUsage]
                    notifier,
                    config,
                    target,
                    receipt,
                    text,
                    partial(runtime._send_text, notifier, target),  # pyright: ignore[reportPrivateUsage]
                    records=pending,
                    text_receipts=[keys[r.record_id] for r in pending],
                )
            except Exception as exc:
                retained.update(r.record_id for r in pending)
                await runtime.deliveries.update(
                    receipt,
                    {
                        "kind": "deferred",
                        "channel": config.notifier_id,
                        "target": target or "",
                        "error_code": error_code(exc),
                        "record_ids": [r.record_id for r in pending],
                    },
                )
            else:
                for record in pending:
                    await storage.set_preference(keys[record.record_id], "delivered")
                await storage.set_preference(receipt, "delivered")
                await runtime.deliveries.update(receipt, None)
    await storage.set_preference(
        "notifications.deferred", json.dumps([r for r in rows if r in retained])
    )


async def reminder_preview(service: MailFlowService, values: dict[str, Any]) -> dict[str, Any]:
    """Read the same reminder windows and receipts used by the scheduler."""
    from mailflow.domain import ActionItem, ActionPlan, RepeatSchedule, reminder_end, to_utc
    from mailflow.recurrence import occurrence, occurrence_on
    from mailflow.runtime import reminder_identity, reminder_times

    item = ActionItem.model_validate(values["item"])
    config = service.config.general
    now = datetime.now(UTC)
    zone = ZoneInfo(config.timezone)
    plans = await service.action_plans()
    plan = next((p for p in plans if p.plan_id == item.plan_id), None)
    whole = bool(values.get("whole_plan"))
    if whole and values.get("repeat"):
        plan = ActionPlan(
            plan_id=item.plan_id or "preview-plan",
            template=item,
            schedule=RepeatSchedule.model_validate(values["repeat"]),
            timezone=config.timezone,
            paused=plan.paused if plan else False,
            skipped=plan.skipped if plan else [],
        )
        item = item.model_copy(update={"plan_id": plan.plan_id})
    policy = await preferences(service, {})
    active = {
        config.notifier_id
        for notifier, config in service.runtime.notification_channels()
        if callable(getattr(notifier, "push_text", None))
    }
    channels = [row["id"] for row in policy["channels"] if row["tasks"] and row["id"] in active]
    result: dict[str, Any] = {
        "times": [],
        "channels": channels,
        "timezone": config.timezone,
        "reason": "",
    }
    reason = (
        "preview_disabled"
        if item.completed_at is not None or not item.reminder_enabled
        else "preview_undated"
        if item.due_at is None
        else "preview_paused"
        if plan is not None and plan.paused
        else "preview_global_off"
        if not config.task_reminders
        else "preview_no_channel"
        if not channels
        else ""
    )
    if reason:
        result["reason"] = service.t("recurrence." + reason)
        return result
    candidates = [item]
    if whole and plan is not None and item.due_at is not None:
        start = max(now.astimezone(zone).date(), item.due_at.astimezone(zone).date())
        for offset in range(367):
            when = occurrence_on(plan, start + timedelta(days=offset))
            if when is None or when <= now or when == to_utc(item.due_at):
                continue
            future = occurrence(plan, when)
            if future.item_id not in plan.skipped:
                candidates.append(future)
            if len(candidates) >= 4:
                break
    times: set[datetime] = set()
    for candidate in candidates:
        if candidate.due_at is None or reminder_end(candidate, config.timezone) <= now:
            continue
        scheduled = candidate
        if plan is not None and candidate.reminder_offsets_minutes is None:
            scheduled = candidate.model_copy(
                update={"reminder_offsets_minutes": plan.template.reminder_offsets_minutes}
            )
        if (
            scheduled.reminder_offsets_minutes is not None
            and candidate.snoozed_until is None
            and to_utc(candidate.due_at) <= now
        ):
            continue
        windows = reminder_times(
            scheduled,
            config.timezone,
            config.reminder_days_before,
            config.reminder_hour,
            config.reminder_minute,
            recurring_default=bool(candidate.plan_id),
        )
        if candidate.snoozed_until is not None:
            windows = [
                (to_utc(candidate.snoozed_until), "snooze." + candidate.snoozed_until.isoformat())
            ]
        past = sorted((when, kind) for when, kind in windows if when <= now)
        windows = past[-1:] + [(when, kind) for when, kind in windows if when > now]
        for when, kind in windows:
            if candidate.reminder_after is not None and when <= to_utc(candidate.reminder_after):
                continue
            key = f"reminder.{reminder_identity(candidate)}.{kind}"
            legacy = f"reminder.{candidate.item_id}.{candidate.due_at.date().isoformat()}.{kind}"
            if await service.storage.get_preference(key) or (
                candidate.snoozed_until is None and await service.storage.get_preference(legacy)
            ):
                continue
            when = max(now, when)
            if in_quiet_hours(config, when):
                local = when.astimezone(zone)
                end = time.fromisoformat(config.quiet_end)
                resume = local.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
                if resume <= local:
                    resume += timedelta(days=1)
                when = to_utc(resume)
            if when < reminder_end(candidate, config.timezone):
                times.add(when)
    result["times"] = [when.astimezone(zone).isoformat() for when in sorted(times)[:3]]
    if not times:
        result["reason"] = service.t("recurrence.preview_none")
    return result


async def send_test_notification(
    service: MailFlowService, values: dict[str, Any]
) -> dict[str, Any]:
    """Explicit connection test, independent of normal notification switches and receipts."""
    import asyncio

    from mailflow.contracts import TargetedNotifier, TextNotifier
    from mailflow.errors import error_text, translated_error
    from mailflow.outbound import pace

    require_admin(service.t)
    identifier = str(values.get("channel", ""))
    selected = next(
        (
            (plugin, config)
            for plugin, config in service.runtime.notification_channels()
            if config.notifier_id == identifier
        ),
        None,
    )
    if selected is None:
        raise translated_error(ValueError, service.t, "experience.channel_not_loaded")
    plugin, config = selected
    if not config.enabled or not callable(getattr(plugin, "push_text", None)):
        raise translated_error(ValueError, service.t, "experience.channel_unsupported")
    targets = targets_of(config)
    if (
        config.provider in {"onebot", "telegram", "openwechat", "wechatpadpro", "whatsapp", "smtp"}
        and not targets
    ):
        raise translated_error(ValueError, service.t, "experience.channel_no_targets")
    targeted = getattr(plugin, "push_to_target", None)
    results: list[dict[str, Any]] = []
    for target in targets if targets and callable(targeted) else [None]:
        try:
            await pace(config)
            operation = (
                cast(TargetedNotifier, plugin).push_to_target(
                    target, service.t("experience.notification_test_body")
                )
                if target is not None
                else cast(TextNotifier, plugin).push_text(
                    service.t("experience.notification_test_body")
                )
            )
            await asyncio.wait_for(operation, 25)
            results.append(
                {
                    "target": target or identifier,
                    "success": True,
                    "message": service.t("experience.notification_test_sent"),
                }
            )
        except Exception as exc:
            results.append(
                {
                    "target": target or identifier,
                    "success": False,
                    "message": error_text(exc, service.t),
                }
            )
    return {"results": results}
