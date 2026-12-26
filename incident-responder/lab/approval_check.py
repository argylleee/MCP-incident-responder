"""Checks that the Claude app can show an approval dialog. It changes nothing.

Connect it to Claude as a stdio server, ask Claude to call approval_check, and answer the dialog.
"""

from typing import Annotated

from mcp.server import MCPServer
from mcp.server.mcpserver import AcceptedElicitation, Elicit, ElicitationResult, Resolve
from pydantic import BaseModel, Field

server = MCPServer("approval-check")


class Approval(BaseModel):
    approve: bool = Field(description="Approve this test action")


async def ask() -> Elicit[Approval]:
    return Elicit("This is a test. Approve a pretend rollback of orders-api? Nothing will change.", Approval)


@server.tool()
async def approval_check(answer: Annotated[ElicitationResult[Approval], Resolve(ask)]) -> str:
    """Ask the user to approve a pretend action, and report the answer that arrived."""
    if isinstance(answer, AcceptedElicitation):
        return "approved" if answer.data.approve else "not approved: the form was sent without a yes"
    return f"not approved: {answer.action}"


if __name__ == "__main__":
    server.run()
