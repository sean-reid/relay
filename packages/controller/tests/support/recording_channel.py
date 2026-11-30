from relay_controller.channels import ChannelError
from relay_controller.messages import Message


class RecordingChannel:
    """Keeps every message it is given. `failures` are raised, one per send, before it keeps any."""

    def __init__(self, failures: list[ChannelError] | None = None) -> None:
        self.sent: list[Message] = []
        self.failures = failures or []

    def send(self, message: Message) -> None:
        if self.failures:
            raise self.failures.pop(0)
        self.sent.append(message)
