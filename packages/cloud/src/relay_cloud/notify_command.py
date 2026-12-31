"""`notify ntfy`: store the ntfy settings of an install in Parameter Store, or remove them.

The token is read from a named environment variable and is never in an argument, a file, a log or
an error. The topic is printed as the address to subscribe to, and in the error that says how to
get it back after a write that stopped halfway.
"""

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import identity, ntfy_params, prompts
from relay_cloud.aws import Connection, refuse_endpoint_variables
from relay_cloud.errors import CloudError
from relay_cloud.prompts import say
from relay_cloud.provider_key import VARIABLE, Secret
from relay_cloud.target import region_for
from relay_domain import notice, ntfy
from relay_domain.commandline import from_checkout
from relay_domain.phone import Notice, UndeliveredError
from relay_notify.delivery import publish

TEST_BODY = "This is a test notice from relay."
DIRECT_BODY = "This is a test notice from relay, sent straight from your computer."
NOT_FOUND = "ParameterNotFound"


@dataclass(frozen=True)
class NotifyOptions:
    profile: str | None = None
    region: str | None = None
    name_prefix: str = "relay"
    topic: str | None = None
    new: bool = False
    url: str | None = None
    token_env: str | None = None
    test: bool = False
    direct: bool = False
    remove: bool = False


def _code(error: Exception) -> str:
    if isinstance(error, ClientError):
        return str(error.response.get("Error", {}).get("Code") or "ClientError")
    return type(error).__name__


def _read(ssm: Any, name: str) -> str | None:
    try:
        return str(ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"])
    except ClientError as error:
        if _code(error) == NOT_FOUND:
            return None
        raise _refused("read", name, "ssm:GetParameter", error) from None
    except BotoCoreError as error:
        raise _refused("read", name, "ssm:GetParameter", error) from None


def _refused(verb: str, name: str, action: str, error: Exception) -> CloudError:
    return CloudError(
        f"Parameter Store would not let me {verb} {name} ({_code(error)}). Allow the profile "
        f"{action} on it and run me again."
    )


def _function_sends(connection: Connection, prefix: str) -> None:
    """Refuses unless the notify function that is live reads an ntfy topic."""
    function = f"{prefix}-notify"
    try:
        found = connection.client("lambda").get_function_configuration(
            FunctionName=function, Qualifier="live"
        )
    except ClientError as error:
        if _code(error) == "ResourceNotFoundException":
            raise CloudError(
                f"There is no function {function} here, so nothing would read a topic. relay has "
                "one when it's installed with a worker. Check --name-prefix and --region, or run "
                f"`{from_checkout('cloud up')}`. I changed nothing."
            ) from None
        raise CloudError(
            f"I couldn't read the settings of {function} ({_code(error)}). I changed nothing."
        ) from None
    except BotoCoreError as error:
        raise CloudError(f"I couldn't reach Lambda ({_code(error)}). I changed nothing.") from None
    if ntfy_params.SENDS not in found.get("Environment", {}).get("Variables", {}):
        raise CloudError(
            "This install's notify function can't send to ntfy yet. Run "
            f"`{from_checkout('cloud update')}` first, then this again. I changed nothing."
        )


def _checked(options: NotifyOptions, environ: Mapping[str, str]) -> Secret | None:
    """Refuses flags that are wrong before anything is read, and returns the token if one is
    named."""
    others = (options.topic, options.url, options.token_env)
    sends = options.test or options.direct
    if options.remove and (options.new or sends or any(v is not None for v in others)):
        raise CloudError(
            "--remove takes none of --topic, --new, --url, --token-env, --test or --direct."
        )
    if options.topic is not None and options.new:
        raise CloudError("Pass --topic or --new, not both.")
    try:
        if options.topic is not None:
            ntfy.checked_topic(options.topic)
    except ValueError:
        raise CloudError("--topic is 22 to 64 characters of A-Z, a-z, 0-9, - and _.") from None
    try:
        if options.url is not None:
            ntfy.checked_url(options.url)
    except ValueError:
        raise CloudError(f"--url is the address of an https server, such as {ntfy.NTFY}.") from None
    if options.token_env is None:
        return None
    if not VARIABLE.match(options.token_env):
        raise CloudError("--token-env must be the name of an environment variable.")
    value = environ.get(options.token_env, "").strip()
    try:
        return Secret(ntfy.checked_token(value))
    except ValueError:
        raise CloudError(
            f"The environment variable {options.token_env} is not set, or does not hold a token: "
            "printable characters with no spaces."
        ) from None


def _delete(ssm: Any, names: list[str]) -> None:
    try:
        ssm.delete_parameters(Names=names)
    except (ClientError, BotoCoreError) as error:
        raise _refused("delete", ", ".join(names), "ssm:DeleteParameters", error) from None


def _way_back(stored: str, topic: str, new: bool) -> str:
    """What to run after a write that stopped with no topic stored."""
    if topic == stored:
        return f"To keep the same address, pass --topic {stored} along with the flags you gave."
    flag = "--new" if new else "your --topic"
    return (
        f"To keep the address your phone has, pass --topic {stored} in place of {flag}. For the "
        f"new address, pass --topic {topic} in place of {flag}, and subscribe to it."
    )


def _store(
    ssm: Any,
    changes: Mapping[str, str],
    drop: list[str],
    *,
    stored: str | None,
    new: bool,
) -> None:
    """Deletes `drop`, then writes `changes` with the topic last: the function sends only while
    there is a topic, so a failure here never pairs a topic or token with the wrong server."""
    if drop:
        _delete(ssm, drop)
    for name in (ntfy_params.URL, ntfy_params.TOKEN, ntfy_params.TOPIC):
        if name not in changes:
            continue
        try:
            ssm.put_parameter(Name=name, Value=changes[name], Type="SecureString", Overwrite=True)
        except (ClientError, BotoCoreError) as error:
            refused = _refused("write", name, "ssm:PutParameter", error)
            if stored is None or ntfy_params.TOPIC not in drop:
                raise refused from None
            raise CloudError(
                f"{refused} No topic is stored now, so relay sends nothing to ntfy. "
                f"{_way_back(stored, changes[ntfy_params.TOPIC], new)}"
            ) from None


def _remove(ssm: Any, account: str, region: str, read: Callable[[str], str]) -> int:
    present = [name for name in ntfy_params.ALL if _read(ssm, name) is not None]
    if not present:
        say("No ntfy settings are stored, so there is nothing to remove.")
        return 0
    say(f"Remove from Parameter Store in AWS account {account} ({region}):")
    for name in present:
        say(f"  {name}")
    say("relay stops sending notices to ntfy. Pushover and email are not touched.")
    if not prompts.confirm(read):
        say("I changed nothing.")
        return 1
    _delete(ssm, present)
    say("Removed.")
    return 0


def _send_test(connection: Connection, partition: str, account: str, prefix: str) -> None:
    topic = f"arn:{partition}:sns:{connection.region}:{account}:{prefix}-owner"
    test = Notice("relay test", TEST_BODY)
    try:
        connection.client("sns").publish(
            TopicArn=topic,
            Subject=test.title,
            Message=test.body,
            MessageAttributes=notice.attributes(test),
        )
    except (ClientError, BotoCoreError) as error:
        raise CloudError(
            f"I couldn't publish the test notice to {prefix}-owner ({_code(error)}). Allow the "
            "profile sns:Publish on it and run me again with --test."
        ) from None
    say(
        f"I published a test notice to {prefix}-owner. A notification titled 'relay test' should "
        "reach your phone within a minute, with a copy in your email."
    )
    say(
        "If it doesn't, run me with --direct to check the server, and look at the log group "
        f"/aws/lambda/{prefix}-notify."
    )


def _send_direct(url: str, topic: str, token: str | None) -> bool:
    """Posts the fixed test sentence from here, and says what the server answered."""
    try:
        publish(url, topic, token, Notice("relay test", DIRECT_BODY))
    except UndeliveredError as error:
        say(f"The direct test notice to {url} was not accepted: {error}.")
        return False
    say(f"The server at {url} accepted the direct test notice.")
    return True


def notify_ntfy(
    options: NotifyOptions,
    *,
    environ: Mapping[str, str] | None = None,
    read: Callable[[str], str] = input,
) -> int:
    environ = os.environ if environ is None else environ
    refuse_endpoint_variables(environ)
    token = _checked(options, environ)
    prefix = prompts.ask(
        "Name prefix",
        "--name-prefix",
        prompts.PREFIX,
        "3 to 12 lowercase letters, digits or hyphens, starting with a letter, "
        "without aws, amazon or cognito in it",
        given=options.name_prefix,
    )
    region = region_for(options.profile, options.region, environ)
    connection = Connection(options.profile, region)
    who = identity.resolve(connection)
    ssm = connection.client("ssm")
    if options.remove:
        return _remove(ssm, who.account, region, read)
    _function_sends(connection, prefix)

    stored = _read(ssm, ntfy_params.TOPIC)
    topic = options.topic or (None if options.new else stored) or ntfy.new_topic()
    stored_url = _read(ssm, ntfy_params.URL)
    url = options.url or stored_url or ntfy.NTFY
    try:
        url = ntfy.checked_url(url)
    except ValueError:
        raise CloudError(
            f"The server stored in {ntfy_params.URL} is not an https address. Pass --url."
        ) from None
    changes: dict[str, str] = {}
    if topic != stored:
        changes[ntfy_params.TOPIC] = topic
    if options.url is not None:
        changes[ntfy_params.URL] = url
    if token is not None:
        changes[ntfy_params.TOKEN] = token.reveal()

    moved = url != (stored_url or ntfy.NTFY).rstrip("/")
    drop: list[str] = []
    # A token is for one server, and a change of server or token passes through no topic at all.
    if moved and _read(ssm, ntfy_params.TOKEN) is not None:
        drop.append(ntfy_params.TOKEN)
    if stored is not None and (moved or token is not None):
        drop.insert(0, ntfy_params.TOPIC)
        changes[ntfy_params.TOPIC] = topic

    if changes:
        say(f"Store in Parameter Store in AWS account {who.account} ({region}), encrypted:")
        for name in changes:
            replaced = " (replaces the topic there)" if name == ntfy_params.TOPIC and stored else ""
            say(f"  {name}{replaced if topic != stored else ''}")
        if ntfy_params.TOKEN in drop:
            hint = "" if token else " Pass --token-env if the new one needs a token."
            say(f"Delete {ntfy_params.TOKEN}: the stored token is for the old server.{hint}")
        say(
            f"The function {prefix}-notify then sends each notice to {url}: its title, its text, "
            "its urgency and a link to the dashboard. Anyone who has the topic's name can read "
            "them."
        )
        if not prompts.confirm(read):
            say("I changed nothing.")
            return 1
        _store(ssm, changes, drop, stored=stored, new=options.new)
        say("Stored.")
    else:
        say("A topic is already stored. Pass --new to make another.")
    say(f"Subscribe in the ntfy app or a browser: {url}/{topic}")
    if options.test:
        partition = who.caller_arn.split(":")[1]
        _send_test(connection, partition, who.account, prefix)
    if options.direct:
        stored_token = token.reveal() if token else _read(ssm, ntfy_params.TOKEN)
        if not _send_direct(url, topic, stored_token):
            return 1
    return 0
