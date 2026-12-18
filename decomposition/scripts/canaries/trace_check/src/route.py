"""Known-bad implementation tree for the trace_check canary.

Planted defect 1: the route tag below is pinned at rev 1 while the manifest
carries that node at rev 2, so the artifact never followed the ratified
contract move.

Planted defect 2: the second tag names an id the manifest does not declare
at all, so this file traces to nothing.

Planted defect 3: core.rules is declared in the manifest and tagged nowhere
in this tree, so it has no implementation any gate can see.
"""


# req~api.route~1
def route(command: str) -> str:
    return command


# req~ghost.node~1
def ghost() -> None:
    return None
