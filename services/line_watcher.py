from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# LINE Store OpenChat/Group title format: "HT-PC [ห้ามพิมพ์ | Hunter ST2  Analysis 📊]"
_OPENCHAT_TITLE_RE = re.compile(r"^(.+?)\s*\[(.+)\]\s*$")


@dataclass(frozen=True)
class LineNotification:
    notif_id: int
    app_name: str
    title: str
    sender: str | None
    body: str
    raw_lines: tuple[str, ...]


class LineNotificationWatcher:
    """
    Polls Windows Toast Notifications from LINE PC via WinRT UserNotificationListener.
    Skips all pre-existing notifications on startup and deduplicates by notif.id.
    """

    def __init__(
        self,
        target_group_name: str = "",
        poll_interval_seconds: float = 1.5,
    ) -> None:
        self.target_group_name = target_group_name.strip().lower()
        self.poll_interval_seconds = max(0.5, poll_interval_seconds)
        self._seen_ids: set[int] = set()
        self._running = False

    async def start(
        self,
        on_notification: Callable[[LineNotification], Awaitable[None]],
    ) -> None:
        try:
            from winrt.windows.ui.notifications import (
                KnownNotificationBindings,
                NotificationKinds,
            )
            from winrt.windows.ui.notifications.management import (
                UserNotificationListener,
                UserNotificationListenerAccessStatus,
            )
        except ImportError as exc:
            raise RuntimeError(
                "WinRT packages are not installed. Run: pip install -r requirements.txt"
            ) from exc

        listener = UserNotificationListener.current
        access = await listener.request_access_async()
        if access != UserNotificationListenerAccessStatus.ALLOWED:
            raise PermissionError(
                f"Windows Notification access denied (status={access}). "
                "Enable notification access in Windows Settings > Privacy & security > Notifications."
            )

        # Snapshot existing notifications so historical alerts are never re-processed
        existing = await listener.get_notifications_async(NotificationKinds.TOAST)
        for notif in existing:
            self._seen_ids.add(int(notif.id))
        logger.info(
            "LINE watcher started (skipped %d existing notifications, target_group=%r)",
            len(self._seen_ids),
            self.target_group_name or "<ALL>",
        )

        self._running = True
        while self._running:
            try:
                notifications = await listener.get_notifications_async(NotificationKinds.TOAST)
                for notif in notifications:
                    notif_id = int(notif.id)
                    if notif_id in self._seen_ids:
                        continue
                    self._seen_ids.add(notif_id)

                    parsed = self._extract_line_notification(
                        notif, KnownNotificationBindings.toast_generic
                    )
                    if parsed is None:
                        continue

                    logger.debug(
                        "LINE Toast [id=%s] title=%r sender=%r body=%r",
                        parsed.notif_id,
                        parsed.title,
                        parsed.sender,
                        parsed.body,
                    )

                    if self.target_group_name and self.target_group_name not in parsed.title.lower():
                        continue

                    await on_notification(parsed)
            except asyncio.CancelledError:
                logger.info("LINE watcher cancelled.")
                raise
            except Exception:
                logger.exception("Error while polling Windows notifications.")

            await asyncio.sleep(self.poll_interval_seconds)

    def stop(self) -> None:
        self._running = False

    @staticmethod
    def _extract_line_notification(notif: object, toast_generic_binding: str) -> LineNotification | None:
        try:
            app_name = str(notif.app_info.display_info.display_name or "")  # type: ignore[attr-defined]
        except Exception:
            app_name = ""

        if "line" not in app_name.lower():
            return None

        try:
            binding = notif.notification.visual.get_binding(toast_generic_binding)  # type: ignore[attr-defined]
            if binding is None:
                return None
            elements = binding.get_text_elements()
            lines = [str(el.text).strip() for el in elements if el.text and str(el.text).strip()]
        except Exception:
            logger.debug("Could not extract text elements from LINE notification.")
            return None

        if not lines:
            return None

        title = lines[0]
        sender: str | None = None
        if len(lines) == 1:
            body = lines[0]
        elif len(lines) == 2:
            # LINE Store OpenChat format: ["Sender [Room Name]", "Message body"]
            m_oc = _OPENCHAT_TITLE_RE.match(title)
            if m_oc:
                sender = m_oc.group(1).strip()
            body = lines[1]
        else:
            # Format: [Group Name, Sender, Message...]
            sender = lines[1]
            body = "\n".join(lines[2:])

        return LineNotification(
            notif_id=int(notif.id),  # type: ignore[attr-defined]
            app_name=app_name,
            title=title,
            sender=sender,
            body=body,
            raw_lines=tuple(lines),
        )

