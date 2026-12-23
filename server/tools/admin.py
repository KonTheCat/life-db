"""Owner-only user management. These tools are hidden from, and refused to, everyone else.

They work on accounts, never on content: nothing here reads another user's documents
or hands out links to their storage.
"""

from fastmcp import FastMCP

from services import user_admin
from services import users as users_service


def register(mcp: FastMCP) -> None:
    owner = users_service.owner_only_check

    @mcp.tool(auth=owner)
    def list_users() -> list[dict]:
        """All accounts: email, status, tier, roles, number of collections and last sign-in."""
        users_service.require_owner()
        return user_admin.list_users()

    @mcp.tool(auth=owner)
    def add_user(email: str, send_invitation: bool = False) -> dict:
        """Create an account for an email address: a database, storage container and sign-in identity.

        Sign-up is closed, so only addresses added here can sign in. Refuses when no shared
        account has headroom. Returns onboarding steps to pass on to the new user. With
        send_invitation=True WorkOS emails an invitation instead of the account being created
        immediately.
        """
        actor = users_service.require_owner()
        return user_admin.add_user(email, send_invitation=send_invitation, actor=actor)

    @mcp.tool(auth=owner)
    def disable_user(email: str) -> dict:
        """Block an account and end its sessions. Data is kept; enable_user reverses this."""
        actor = users_service.require_owner()
        return user_admin.disable_user(email, actor=actor)

    @mcp.tool(auth=owner)
    def enable_user(email: str) -> dict:
        """Re-open a disabled account."""
        actor = users_service.require_owner()
        return user_admin.enable_user(email, actor=actor)

    @mcp.tool(auth=owner)
    def delete_user(email: str, confirm_email: str) -> dict:
        """PERMANENTLY delete a disabled account: its database, files and sign-in identity.

        Irreversible except from Azure-side backups, and there is no export. Disable the user
        first, and repeat their email in confirm_email. Ask the owner to confirm before calling.
        """
        actor = users_service.require_owner()
        return user_admin.delete_user(email, confirm_email, actor=actor)
