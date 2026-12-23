"""Local link state: never synthesize board MQTT offline messages."""
BROKER_KEEPALIVE = 10


def board_link_label(broker_connected, board_online):
    if not broker_connected:
        return "UNKNOWN (BROKER)"
    if board_online is True:
        return "ONLINE"
    if board_online is False:
        return "OFFLINE"
    return "UNKNOWN"


class BrokerLink:
    def __init__(self):
        self.state = "MANUAL"

    def transition(self, state):
        changed = self.state != state
        previous = self.state
        self.state = state
        return changed, previous
