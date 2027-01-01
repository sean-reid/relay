"""What `--help` says about each command. The README's list of commands is SUMMARIES."""

from relay_cloud import finish_command
from relay_domain import installed
from relay_domain.commandline import relay_command

_WHEEL = installed.from_wheel()
_SETS_UP = (
    "It sets up the version of relay you have installed. "
    if _WHEEL
    else "It sets up the commit you have checked out, which must be on relay's main branch. "
)
_BEFORE_UPDATE = (
    "It brings AWS to the version of relay you have installed, so install a newer release first. "
    if _WHEEL
    else "Pull relay's main branch first. "
)
_STACK_SOURCE = "the ref" if _WHEEL else "the commit"
_FINISH_WHERE = (
    "Run it with the version of relay that printed the block. "
    if _WHEEL
    else "Run it from the relay folder, at the commit the block names. "
)

SUMMARIES = {
    "up": "Set relay up in your AWS account, or check the install that's there.",
    "status": "Show what relay is doing and whether anything needs you.",
    "update": "Bring relay in AWS to the version of relay you are running.",
    "limit": "Show or change the monthly limit on model spend.",
    "down": "Remove relay from your AWS account, with its run history.",
    "module": "Get a module block for a Terraform or OpenTofu stack you already have.",
    "finish": "Finish the setup after your stack has applied that block.",
}

NOTIFY = "Set up the notices your phone gets."
NOTIFY_NTFY = (
    "Send relay's notices to an ntfy topic, and show the address to subscribe to.\n\n"
    "ntfy is free and needs no account. It stores the topic in Parameter Store, encrypted, and "
    "writes nothing until you type yes. Anyone who has the topic's name reads its notices."
)

_DETAILS = {
    "up": (
        "It asks a few questions, shows everything it will create and what that costs, and "
        "changes nothing until you type yes. You get a dashboard, a worker machine that runs "
        "only when there's work, and a GitHub App that opens the pull requests.",
        _SETS_UP + "If it stops, run it again and it carries on.",
        "With --dashboard-domain it serves the dashboard on your own host name. It prints a DNS "
        "record for you to add, waits up to 30 minutes for AWS to issue the certificate, then "
        "prints a second record that points the host name at CloudFront.",
        "A first install makes the worker a t4g.large with a 64 GB data volume. "
        "--worker-instance-type and --worker-volume-gb choose another, and an install that "
        "is there keeps its worker's size, which `update` changes.",
    ),
    "status": (
        f"It changes nothing. Sign in with `{relay_command('login')}` first to see the worker and this "
        "month's spend too.",
        "Exit code 0: nothing needs you. 3: something needs you, or a line couldn't be read. "
        "1: no install was found, or AWS couldn't be read.",
    ),
    "update": (
        _BEFORE_UPDATE + "It shows which parts move from which commit, and "
        "changes nothing until you type yes. If the worker machine is running, it sets the "
        "worker's release, which makes the worker finish what it is running and stop, waits for "
        "that for up to three hours, and then moves the rest. If it stops halfway, or you press "
        "Ctrl-C, run it again and it carries on.",
        f"For an install in your own Terraform stack, set {_STACK_SOURCE} in the module block and "
        "apply it first. Then run `update`, and it prints the command with --outputs to use.",
        "--worker-instance-type and --worker-volume-gb resize the worker. The machine's type "
        "changes in place while it is stopped, and the data volume grows in place and keeps its "
        "contents. A volume can't be made smaller.",
    ),
    "limit": (
        "Without --month-usd it shows the limit and this month's spend, and changes nothing. "
        f"Sign in with `{relay_command('login')}` first to see the spend.",
        "With --month-usd it shows the new figure and changes nothing until you type yes. Then it "
        "sets the worker's parameter, the API's setting and the stored answers, and reads each "
        "back. A worker machine that is up takes the new limit when it next boots, not when its "
        "loop restarts.",
        "For an install in your own Terraform stack, the API's figure is your block's "
        "month_limit_usd, which you edit and apply.",
    ),
    "down": (
        "It lists what goes and what stays, and asks for the account number. The run history, "
        "the stored keys and relay's files on this computer go too. The GitHub App stays on "
        "GitHub, where only you can delete it. The DNS records you added for a dashboard host "
        "name stay at your DNS host, and you remove them there.",
        "If it stops, run it again and it carries on. At the end it looks for anything left in "
        "AWS and names it.",
        "For an install in your own Terraform stack, it empties the data and turns off what "
        "starts the worker, then you take the module block out of your stack and apply. Run it "
        "again after that and it removes the rest. The first time it needs --outputs, and it "
        "prints the command that gets it.",
    ),
    "module": (
        "Use it instead of `up` when your own stack should own relay's resources. It asks the "
        "same questions, shows what the block will create and what that costs, and changes "
        "nothing until you type yes. Then it stores the API key, uploads relay's code and "
        "prints the block.",
        "Paste the block into your stack and apply it as usual. Then run this"
        + (":" if _WHEEL else " from the relay folder:"),
        finish_command.command(),
    ),
    "finish": (
        _FINISH_WHERE + "It uploads the dashboard, "
        "makes your login and sets up the GitHub App. It changes nothing until you type yes, "
        "and never anything your stack owns. If it stops, run it again and it carries on.",
        "It needs what your stack's `relay` output says:",
        finish_command.command(),
    ),
}


def of(command: str) -> str:
    return "\n\n".join((SUMMARIES[command], *_DETAILS[command]))
