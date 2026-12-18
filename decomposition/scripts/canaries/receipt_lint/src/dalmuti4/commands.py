def route(command, now=None):
    if command.kind == "play":
        write_receipt(command.event_id)
        return Accepted(command)
    if command.kind == "pass":
        return RefusedStale(command)
    return HANDLERS[command.kind](command)
