from fastmcp import FastMCP

from services import export as export_service
from services.users import current_user


def register(mcp: FastMCP) -> None:
    @mcp.tool
    def export_my_data() -> dict:
        """Export all of the caller's own documents, schemas and notifications to a zip stored in
        their own storage container, and return a short-lived download link (15 minutes).

        Attachments are not copied into the zip: they stay in storage and are listed in its
        manifest (use get_download_urls for individual files). Only the newest 5 exports are kept.
        Give the link to the user as-is.
        """
        return export_service.create_export(current_user())

    @mcp.tool
    def list_my_exports() -> list[dict]:
        """The caller's stored exports, newest first, each with a fresh 15-minute download link."""
        return export_service.list_exports(current_user())
