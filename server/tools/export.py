from fastmcp import FastMCP

from services import export as export_service
from services.users import current_user


def register(mcp: FastMCP) -> None:
    @mcp.tool
    def export_my_data(include_attachments: bool = False) -> dict:
        """Export all of the caller's own documents, schemas and notifications to a zip stored in
        their own storage container.

        Without include_attachments (the default) the zip is ready when this returns, with a
        download link valid for 24 hours. Attachment files stay in storage; the manifest lists
        them, and get_download_urls fetches individual ones.

        With include_attachments=true the zip is a complete backup: every attachment file
        goes into it (attachments/<collection>/<document id>/<attachment id>-<filename>),
        plus any stored file that no document references (attachments/_orphaned/). The manifest
        reports files that are referenced but missing from storage, and orphaned ones. This can
        take minutes, so it runs in the background and this call returns state "building" at
        once: call list_my_exports to follow the progress and to get the link when it is ready.

        There is one export per user: a new one replaces the previous one when it succeeds, only
        one can be built at a time (a second call is refused while one runs), and an export is
        deleted after 7 days. Give the link to the user as-is.
        """
        return export_service.create_export(current_user(), include_attachments)

    @mcp.tool
    def list_my_exports() -> list[dict]:
        """The caller's export, newest first, each ready one with a fresh 24-hour download link.

        A row with state "building" is an export still being built (with its progress); a
        row with state "failed" says why the last build failed. Ready rows have state "ready".
        """
        return export_service.list_exports(current_user())
