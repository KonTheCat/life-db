from fastmcp import FastMCP

from services import notifications as notifications_service
from services.users import current_user


def register(mcp: FastMCP) -> None:
    @mcp.tool
    def schedule_notification(
        due_at: str,
        message: str,
        lead_minutes: int = 0,
        item_ref: dict | None = None,
        channel: str = "telegram",
    ) -> dict:
        """Schedule a reminder.

        due_at: ISO 8601 UTC timestamp — the notification fires within
                roughly a minute of due_at (Service Bus scheduled delivery).
                May be at most 100 years in the future.
                For a relative time ("in 20 minutes", "tomorrow at 9am"),
                call get_current_time first rather than estimating now().
        message: the text to send, 1-4000 characters.
        item_ref: optional {"collection": ..., "docId": ...} linking this
                  reminder to a document elsewhere in the database.
        """
        return notifications_service.create_notification(
            current_user(),
            due_at, message, lead_minutes, item_ref, channel
        )

    @mcp.tool
    def cancel_notification(id: str) -> dict:
        """Cancel a pending notification. Fails if it's already sent/failed/cancelled."""
        return notifications_service.cancel(current_user(), id)

    @mcp.tool
    def list_notifications(status: str | None = None) -> list[dict]:
        """List notifications, optionally filtered by status (pending/sent/cancelled/failed/undeliverable)."""
        return notifications_service.list_notifications(current_user(), status)

    @mcp.tool
    def send_now(id: str) -> dict:
        """Deliver a pending notification immediately, bypassing its due_at."""
        user = current_user()
        doc = notifications_service.get_by_id(user, id)
        if doc["status"] != "pending":
            raise ValueError(f"notification '{id}' is '{doc['status']}', not pending")
        return notifications_service.dispatch_one(user, doc)
