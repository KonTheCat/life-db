from fastmcp import FastMCP

from services import storage as storage_service
from services.users import current_user


def register(mcp: FastMCP) -> None:
    @mcp.tool
    def create_upload(collection: str, doc_id: str, filename: str, content_type: str | None = None) -> dict:
        """Step 1 of uploading a file of any size: get a short-lived (10 min) write-only URL.

        The file bytes must NOT pass through you. In your code-execution sandbox, run the
        returned `curl_command`, replacing only `<local_file>` with the file's path. The real
        URL is already in it: use it exactly as returned and never retype, shorten or add
        parameters to it. A 201 response means success; a 403 almost always means the URL was
        altered or has expired (10 minutes), so retry with the unmodified URL or call
        create_upload again. Then call finalize_upload with the returned attachment_id.
        Requires code-execution network egress to *.blob.core.windows.net.
        """
        return storage_service.create_upload(current_user(), collection, doc_id, filename, content_type)

    @mcp.tool
    def finalize_upload(
        collection: str,
        doc_id: str,
        attachment_id: str,
        sha256: str | None = None,
        tags: list[str] | None = None,
        ocr_text: str | None = None,
    ) -> dict:
        """Step 2: after PUTting the file to the create_upload URL, attach it to the document.

        Reads size and content type from the stored file. Pass sha256 (hex, computed in your
        sandbox with sha256sum) to have the server verify integrity; on mismatch the file is
        deleted. tags / ocr_text are optional and stored with the attachment for later search.
        Safe to call again for the same attachment_id.
        """
        return storage_service.finalize_upload(current_user(), collection, doc_id, attachment_id, sha256, tags, ocr_text)

    @mcp.tool
    def upload_text_attachment(
        collection: str, doc_id: str, filename: str, text: str, content_type: str = "text/plain"
    ) -> dict:
        """Attach small text (<=256 KiB, e.g. notes, markdown, JSON, CSV) to a document directly.
        For binary files or anything larger use create_upload + finalize_upload.
        """
        return storage_service.upload_text_attachment(current_user(), collection, doc_id, filename, text, content_type)

    @mcp.tool
    def get_download_urls(collection: str, doc_id: str, attachment_ids: list[str], expiry_minutes: int = 15) -> list[dict]:
        """Get short-lived read-only download URLs for one or more attachments.

        Fetch them in your code-execution sandbox (curl -sS -o <filename> "<url>") instead of
        reading content inline, e.g. to combine several files into a PDF. Requires sandbox
        network egress to *.blob.core.windows.net. At most 50 attachment_ids per call.
        """
        return storage_service.get_download_urls(current_user(), collection, doc_id, attachment_ids, expiry_minutes)

    @mcp.tool
    def list_attachments(collection: str, doc_id: str) -> list[dict]:
        """List attachment metadata (filename, content_type, size, uploaded_at) for a document."""
        return storage_service.list_attachments(current_user(), collection, doc_id)

    @mcp.tool
    def get_attachment_link(collection: str, doc_id: str, attachment_id: str, expiry_minutes: int = 15) -> str:
        """Get a time-limited download URL for an attachment (default 15 min expiry).
        Never returns file content inline or an unexpiring URL.
        """
        return storage_service.get_attachment_link(current_user(), collection, doc_id, attachment_id, expiry_minutes)

    @mcp.tool
    def delete_attachment(collection: str, doc_id: str, attachment_id: str) -> dict:
        """Delete an attachment from a document."""
        return storage_service.delete_attachment(current_user(), collection, doc_id, attachment_id)
