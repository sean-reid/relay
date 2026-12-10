"""What `update` says of a worker that is resized or whose volume grows."""

from relay_cloud.update_screen import _row
from relay_cloud.worker_size import Resize, resize_rows


def test_the_update_rows_say_what_is_resized_and_what_it_costs() -> None:
    both = dict(resize_rows(Resize("t4g.large", "r7g.large", 64, 100)))
    machine = _row("Worker machine", both["Worker machine"])
    assert "stopped now, and its type changes in place from t4g.large (2 vCPU, 8 GB) to" in machine
    assert (
        "r7g.large (2 vCPU, 16 GB). The apply starts it, so I stop it again straight after."
        in machine
    )
    assert (
        "It runs the same release, and starts when a run needs it. Awake it costs $0.1121 an hour"
        in machine
    )
    assert "from $0.0722 an hour" in machine
    assert (
        "grown in place from 64 GB to 100 GB, and what is on it stays" in both["Worker data volume"]
    )
    assert "bills $2.88 a month more" in both["Worker data volume"]
    assert dict(resize_rows(Resize("t4g.large", "r7g.large", 64, 64))).keys() == {"Worker machine"}
    assert dict(resize_rows(Resize("t4g.large", "t4g.large", 64, 100))).keys() == {
        "Worker data volume"
    }
    unknown = dict(resize_rows(Resize("t4g.large", "g5g.xlarge", 64, 64)))["Worker machine"]
    assert "Awake it costs price not known for g5g.xlarge" in unknown
