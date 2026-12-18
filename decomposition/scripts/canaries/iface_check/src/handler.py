"""Known-bad interface layer for the iface_check canary. req~api.handler~1

Planted defect 1: `route` is public and carries no parameter or return
annotation, so its interface is unstated.

Planted defect 2: `dispatch` is public and its whole signature is
*args/**kwargs, so it declares no interface at all.
"""


def route(command):
    return command


def dispatch(*args, **kwargs):
    return None
