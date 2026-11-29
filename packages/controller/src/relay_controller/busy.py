"""The refusal a second controller gets when another one holds the run."""

from relay_controller.session import ControllerError


class RunBusyError(ControllerError):
    pass
