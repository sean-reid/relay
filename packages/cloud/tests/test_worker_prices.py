"""What the up screen says of the worker machine's type and its price."""

from decimal import Decimal

from relay_cloud import prices, worker_screen
from relay_cloud.plans import summarize
from relay_cloud.prices import Worker
from relay_cloud.screen import Facts, render

SHA = "0123456789abcdef0123456789abcdef01234567"


def facts(worker: Worker, kept: bool) -> Facts:
    return Facts(
        account="123456789012",
        region="us-west-2",
        profile=None,
        caller="arn:aws:iam::123456789012:user/me",
        prefix="relay",
        email="owner@example.com",
        month_limit="5",
        state_bucket="relay-tfstate-x",
        bucket_plan=None,
        plan=summarize({"resource_changes": []}),
        dashboard_files=0,
        user_missing=False,
        worker=worker_screen.WorkerFacts(worker, kept, "f" * 40, worker_screen.KEY_STORE),
    )


def test_the_prices_are_the_ones_of_the_price_list_and_a_type_not_in_it_has_none() -> None:
    assert prices.hourly("r7g.large") == Decimal("0.1071")
    assert prices.hourly("t4g.large") == prices.INSTANCE_HOURLY == Decimal("0.0672")
    assert prices.awake_per_hour("r7g.large") == Decimal("0.1121")
    assert prices.size("r7g.large") == "2 vCPU, 16 GB"
    assert prices.hourly("g5g.xlarge") is None
    assert prices.awake_per_hour("g5g.xlarge") is None
    assert prices.size("g5g.xlarge") is None


def test_the_up_screen_prices_the_type_it_will_make() -> None:
    text = render(facts(Worker(SHA, "us-west-2a", "r7g.large", 100), False))
    assert "a r7g.large (2 vCPU, 16 GB) in us-west-2a, with a 100 GB data volume" in text
    assert "$0.1121 an hour ($0.1071 for the r7g.large, $0.005 for its public IPv4" in text
    assert "$0.0672" not in text
    assert "$8.64 a month for the disks (100 GB data and 8 GB root" in text
    assert "CPU credits" not in text


def test_a_type_without_a_price_says_so_and_shows_no_other_type_s() -> None:
    text = render(facts(Worker(SHA, "us-west-2a", "g5g.xlarge", 64), False))
    assert "Worker, while awake: price not known for g5g.xlarge." in text
    assert "an hour (" not in text
    assert "$0.0672" not in text


def test_a_t4g_still_gets_its_cpu_credit_line() -> None:
    text = render(facts(Worker(SHA, "us-west-2a", "t4g.xlarge", 64), False))
    assert "$0.1394 an hour ($0.1344 for the t4g.xlarge" in text
    assert "CPU credits: a t4g runs in unlimited mode" in text
