# mypy: disable-error-code="attr-defined,assignment,import-untyped,index"
"""The AWS stand-in: a moto server with the CloudFront calls that infra/relay needs.

moto 5.2 cannot list cache policies, hold response headers policies or publish a function, and
the dashboard's distribution uses all three. They are added here the way moto's own origin access control
is, with the config stored as sent and returned as stored. The same goes for the budget calls that
the worker's budget reads back. Run as
`python stand_in_server.py --host 127.0.0.1 --port N`. With STAND_IN_PORT_FILE set, the port it
bound is written there, which is how port 0 is used.
"""

import io
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs

import stand_in_fast  # noqa: F401
import stand_in_snapshot  # noqa: F401
import stand_in_stages  # noqa: F401
import xmltodict
from moto.acm.models import CertBundle
from moto.awslambda.models import LambdaAlias, LambdaBackend, LambdaFunction
from moto.budgets.responses import BudgetsResponse
from moto.cloudfront.models import DefaultCacheBehaviour, ViewerCertificate
from moto.cloudfront.responses import CloudFrontResponse
from moto.codebuild import responses as codebuild_responses
from moto.cognitoidp.exceptions import InvalidParameterException
from moto.cognitoidp.models import CognitoIdpBackend
from moto.cognitoidp.responses import CognitoIdpResponse
from moto.core.exceptions import JsonRESTError
from moto.core.responses import ActionResult, EmptyResult
from moto.core.utils import utcnow
from moto.ec2.models.instances import Instance
from moto.kms.models import KmsBackend
from moto.s3.models import S3Backend
from moto.s3.responses import S3Response
from moto.server import DomainDispatcherApplication, main
from moto.servicequotas.responses import ServiceQuotasResponse
from moto.sns.responses import SNSResponse
from werkzeug.serving import BaseWSGIServer

CACHING_OPTIMIZED = "658327ea-f89d-4fab-a63d-7e88639e58f6"
_MANAGED_CONFIG = {
    "Name": "Managed-CachingOptimized",
    "Comment": "Policy with caching enabled.",
    "DefaultTTL": 86400,
    "MaxTTL": 31536000,
    "MinTTL": 1,
    "ParametersInCacheKeyAndForwardedToOrigin": {
        "EnableAcceptEncodingGzip": True,
        "EnableAcceptEncodingBrotli": True,
        "HeadersConfig": {"HeaderBehavior": "none"},
        "CookiesConfig": {"CookieBehavior": "none"},
        "QueryStringsConfig": {"QueryStringBehavior": "none"},
    },
}
_POLICIES: dict[str, dict[str, Any]] = {}


def _managed() -> dict[str, Any]:
    return {
        "Id": CACHING_OPTIMIZED,
        "LastModifiedTime": datetime(2020, 1, 1, tzinfo=UTC),
        "CachePolicyConfig": _MANAGED_CONFIG,
    }


def _policy(identifier: str) -> dict[str, Any]:
    return _POLICIES[identifier]


def list_cache_policies(self: CloudFrontResponse) -> ActionResult:
    items = [{"Type": "managed", "CachePolicy": _managed()}]
    return ActionResult(
        {"CachePolicyList": {"MaxItems": 100, "Quantity": len(items), "Items": items}}
    )


def get_cache_policy(self: CloudFrontResponse) -> ActionResult:
    if self._get_param("Id") != CACHING_OPTIMIZED:
        raise KeyError("only the managed caching policy exists in the stand-in")
    return ActionResult({"CachePolicy": _managed(), "ETag": "E1"})


def _stored(config: dict[str, Any], identifier: str) -> dict[str, Any]:
    return {
        "Id": identifier,
        "LastModifiedTime": datetime.now(UTC),
        "ResponseHeadersPolicyConfig": config,
    }


def create_response_headers_policy(self: CloudFrontResponse) -> ActionResult:
    identifier = secrets.token_hex(16)
    _POLICIES[identifier] = _stored(self._get_param("ResponseHeadersPolicyConfig", {}), identifier)
    return ActionResult({"ResponseHeadersPolicy": _POLICIES[identifier], "ETag": "E1"})


def get_response_headers_policy(self: CloudFrontResponse) -> ActionResult:
    return ActionResult({"ResponseHeadersPolicy": _policy(self._get_param("Id")), "ETag": "E1"})


def update_response_headers_policy(self: CloudFrontResponse) -> ActionResult:
    identifier = self._get_param("Id")
    _policy(identifier)
    config = self._get_param("ResponseHeadersPolicyConfig", {})
    _POLICIES[identifier] = _stored(config, identifier)
    return ActionResult({"ResponseHeadersPolicy": _POLICIES[identifier], "ETag": "E1"})


def delete_response_headers_policy(self: CloudFrontResponse) -> EmptyResult:
    _POLICIES.pop(self._get_param("Id"), None)
    return EmptyResult()


def publish_function(self: CloudFrontResponse) -> ActionResult:
    function = self.backend.describe_function(name=self._get_param("Name"))
    function.stage = "LIVE"
    function.status = "UNASSOCIATED"
    return ActionResult({"FunctionSummary": function.function_summary})


def describe_subscribers_for_notification(self: BudgetsResponse) -> str:
    wanted = self._get_param("Notification")
    budget = self.backend.budgets[self._get_param("AccountId")][self._get_param("BudgetName")]
    found = [n.subscribers for n in budget.notifications if n.details == wanted]
    return json.dumps({"Subscribers": found[0] if found else []})


def _quota(name: str) -> str | None:
    """A quota file in the control directory, which a test writes to say what the account has."""
    path = os.path.join(os.environ.get("STAND_IN_CONTROL_DIR", ""), name)
    return open(path).read().strip() if os.path.exists(path) else None


def _quota_reply(self: ServiceQuotasResponse, value: str) -> str:
    params = json.loads(self.body)
    return json.dumps(
        {
            "Quota": {
                "ServiceCode": params.get("ServiceCode"),
                "QuotaCode": params.get("QuotaCode"),
                "QuotaName": "Running On-Demand Standard instances",
                "Value": float(value),
            }
        }
    )


def get_service_quota(self: ServiceQuotasResponse) -> str:
    applied = _quota("quota-applied")
    if applied is None:
        raise JsonRESTError("NoSuchResourceException", "The account has no applied value.")
    return _quota_reply(self, applied)


def get_aws_default_service_quota(self: ServiceQuotasResponse) -> str:
    return _quota_reply(self, _quota("quota") or "32")


_list_subscriptions = SNSResponse.list_subscriptions_by_topic


def list_subscriptions_by_topic(self: SNSResponse) -> ActionResult:
    """AWS lists an email subscription as PendingConfirmation until its owner clicks the link in
    the message; moto lists its ARN at once. A file named confirmed-<topic name> in the control
    directory stands for that click."""
    done = _list_subscriptions(self)
    topic = str(self._get_param("TopicArn")).rsplit(":", 1)[-1]
    clicked = os.path.exists(os.path.join(CONTROL or "", f"confirmed-{topic}"))
    listed = []
    for found in done.result["Subscriptions"]:
        pending = found.protocol == "email" and not clicked
        listed.append(
            {
                "SubscriptionArn": "PendingConfirmation" if pending else found.arn,
                "Owner": found.owner,
                "Protocol": found.protocol,
                "Endpoint": found.endpoint,
                "TopicArn": found.topic_arn,
            }
        )
    return ActionResult({"Subscriptions": listed, "NextToken": done.result.get("NextToken")})


ServiceQuotasResponse.get_service_quota = get_service_quota
ServiceQuotasResponse.get_aws_default_service_quota = get_aws_default_service_quota


_delete_user_pool = CognitoIdpBackend.delete_user_pool


def delete_user_pool_unless_protected(self: CognitoIdpBackend, user_pool_id: str) -> None:
    """moto stores a pool's DeletionProtection and ignores it; AWS refuses to delete a pool that
    has it ACTIVE, until an update sets it INACTIVE."""
    pool = self.describe_user_pool(user_pool_id)
    if pool.extended_config.get("DeletionProtection") == "ACTIVE":
        raise InvalidParameterException(
            "User pool cannot be deleted while deletion protection is active."
        )
    _delete_user_pool(self, user_pool_id)


CognitoIdpBackend.delete_user_pool = delete_user_pool_unless_protected
_update_user_pool = CognitoIdpBackend.update_user_pool
FIXED_AT_CREATION = ("UsernameAttributes", "AliasAttributes", "Schema", "UsernameConfiguration")


def update_user_pool_without_the_pair(
    self: CognitoIdpBackend, user_pool_id: str, extended_config: dict[str, Any]
) -> None:
    """What the stand-in holds of Cognito's rules for an update. Not confirmed on real AWS: that
    a pool read back has UnusedAccountValidityDays beside the temporary password validity, and
    that sending both is refused; that verification messages are refused only when they differ
    from their template; that an update resets the authenticator app, which only
    SetUserPoolMfaConfig can set; and that it leaves what a pool was made with, such as the
    username attributes. Each was set from what a command or the AWS provider sends, so a test
    that depends on one says so."""
    admin = extended_config.get("AdminCreateUserConfig") or {}
    policy = (extended_config.get("Policies") or {}).get("PasswordPolicy") or {}
    if "UnusedAccountValidityDays" in admin and "TemporaryPasswordValidityDays" in policy:
        raise InvalidParameterException(
            "Please use TemporaryPasswordValidityDays in PasswordPolicy instead of "
            "UnusedAccountValidityDays."
        )
    template = extended_config.get("VerificationMessageTemplate") or {}
    if (
        any(
            name in extended_config and extended_config[name] != template.get(inside)
            for name, inside in (
                ("EmailVerificationMessage", "EmailMessage"),
                ("EmailVerificationSubject", "EmailSubject"),
                ("SmsVerificationMessage", "SmsMessage"),
            )
        )
        and template
    ):
        raise InvalidParameterException(
            "Please use VerificationMessageTemplate instead of the separate verification messages."
        )
    pool = self.describe_user_pool(user_pool_id)
    fixed = {k: v for k, v in pool.extended_config.items() if k in FIXED_AT_CREATION}
    _update_user_pool(self, user_pool_id, extended_config)
    pool.extended_config.update(fixed)
    pool.token_mfa_config = None
    pool.sms_mfa_config = None


CognitoIdpBackend.update_user_pool = update_user_pool_without_the_pair


def delete_resource_server(self: CognitoIdpResponse) -> EmptyResult:
    """moto can make and read a pool's resource servers and answers a delete with a server error."""
    pool_id, identifier = self._get_param("UserPoolId"), self._get_param("Identifier")
    self.backend.describe_resource_server(pool_id, identifier)
    del self.backend.describe_user_pool(pool_id).resource_servers[identifier]
    return EmptyResult()


CognitoIdpResponse.delete_resource_server = delete_resource_server

_BUDGET_TAGS: dict[str, dict[str, str]] = {}
_create_budget = BudgetsResponse.create_budget


def _budget_name(self: BudgetsResponse) -> str:
    return str(self._get_param("ResourceARN")).rsplit("/", 1)[-1]


def create_budget(self: BudgetsResponse) -> str:
    done = _create_budget(self)
    name = self._get_param("Budget")["BudgetName"]
    _BUDGET_TAGS[name] = {t["Key"]: t["Value"] for t in self._get_param("ResourceTags", [])}
    return done


def tag_resource(self: BudgetsResponse) -> str:
    tags = {t["Key"]: t["Value"] for t in self._get_param("ResourceTags", [])}
    _BUDGET_TAGS.setdefault(_budget_name(self), {}).update(tags)
    return json.dumps({})


def untag_resource(self: BudgetsResponse) -> str:
    for key in self._get_param("ResourceTagKeys", []):
        _BUDGET_TAGS.get(_budget_name(self), {}).pop(key, None)
    return json.dumps({})


def list_tags_for_resource(self: BudgetsResponse) -> str:
    tags = _BUDGET_TAGS.get(_budget_name(self), {})
    return json.dumps({"ResourceTags": [{"Key": k, "Value": v} for k, v in tags.items()]})


BudgetsResponse.create_budget = create_budget
BudgetsResponse.tag_resource = tag_resource
BudgetsResponse.untag_resource = untag_resource
BudgetsResponse.describe_subscribers_for_notification = describe_subscribers_for_notification
BudgetsResponse.list_tags_for_resource = list_tags_for_resource
SNSResponse.list_subscriptions_by_topic = list_subscriptions_by_topic


def _groups_of(self: Instance) -> list[Any]:
    """An instance launched with a network interface lists no security groups of its own, and
    AWS lists the interface's."""
    own = self.__dict__.get("_own_groups") or []
    first = (self.__dict__.get("nics") or {}).get(0)
    return list(own) or (list(first._group_set) if first is not None else [])


def _set_groups(self: Instance, groups: list[Any]) -> None:
    self.__dict__["_own_groups"] = groups


Instance.security_groups = property(_groups_of, _set_groups)
_start = Instance.start


def _start_afresh(self: Instance) -> Any:
    """EC2 reports the time of the latest start as the launch time; moto keeps the first."""
    self.launch_time = utcnow()
    return _start(self)


Instance.start = _start_afresh

PATCHES = (
    publish_function,
    list_cache_policies,
    get_cache_policy,
    create_response_headers_policy,
    get_response_headers_policy,
    update_response_headers_policy,
    delete_response_headers_policy,
)

for _patch in PATCHES:
    setattr(CloudFrontResponse, _patch.__name__, _patch)

_checked_source = codebuild_responses._validate_required_params_source


def _source_without_location(source: dict[str, Any]) -> None:
    """CodeBuild takes a NO_SOURCE project with only a buildspec; moto asks for a location."""
    if source.get("type") != "NO_SOURCE":
        _checked_source(source)


codebuild_responses._validate_required_params_source = _source_without_location

# moto stores or returns these differently from what it was given, which makes a second plan of
# an unchanged deployment show updates that AWS would not.

_cache_behaviour_init = DefaultCacheBehaviour.__init__


def _behaviour_init(self: DefaultCacheBehaviour, config: dict[str, Any]) -> None:
    _cache_behaviour_init(self, config)
    self.function_associations = config.get("FunctionAssociations") or {"Quantity": 0}
    if "ForwardedValues" not in config:
        self.forwarded_values = None


_certificate_init = ViewerCertificate.__init__


def _certificate_init_as_sent(self: ViewerCertificate, config: dict[str, Any]) -> None:
    _certificate_init(self, config)
    self.ssl_support_method = config.get("SSLSupportMethod") or ""
    if self.acm_certificate_arn or self.iam_certificate_id:
        self.cloud_front_default_certificate = config.get("CloudFrontDefaultCertificate", False)


_default_key = KmsBackend._generate_default_keys
_default_key_lock = threading.Lock()


def _default_key_once(self: KmsBackend, alias_name: str) -> str | None:
    """Two calls at once each made a default key, and a lookup of the alias then found two."""
    with _default_key_lock:
        for key in self.keys.values():
            if alias_name in key.aliases:
                return str(key.id)
        return _default_key(self, alias_name)


KmsBackend._generate_default_keys = _default_key_once

_lambda_init = LambdaFunction.__init__
_lambda_configuration = LambdaFunction.get_configuration
_lambda_update = LambdaFunction.update_configuration


def _function_init(
    self: LambdaFunction, account_id: str, spec: dict[str, Any], *a: Any, **k: Any
) -> None:
    _lambda_init(self, account_id, spec, *a, **k)
    self.logging_config = spec.get("LoggingConfig")


def _function_configuration(self: LambdaFunction, on_create: bool = False) -> dict[str, Any]:
    config = _lambda_configuration(self, on_create)
    config["LoggingConfig"] = self.logging_config or {
        "LogFormat": "Text",
        "LogGroup": f"/aws/lambda/{self.function_name}",
    }
    if os.path.exists(os.path.join(CONTROL or "", "environment-error")):
        config["Environment"] = {"Error": {"ErrorCode": "KMSAccessDeniedException"}}
    return config


def _function_update(self: LambdaFunction, updates: dict[str, Any]) -> dict[str, Any]:
    if "LoggingConfig" in updates:
        self.logging_config = updates["LoggingConfig"]
    return _lambda_update(self, updates)


_alias_update = LambdaAlias.update
_alias_backend_update = LambdaBackend.update_alias
_REQUEST = threading.local()
ALIAS_PATH = re.compile(r"^/2015-03-31/functions/[^/]+/aliases/[^/]+$")


def _alias_update_with_new_revision(self: LambdaAlias, *args: Any) -> None:
    """Every change of an alias gives it a new revision, as Lambda does."""
    _alias_update(self, *args)
    self.revision_id = secrets.token_hex(16)


def _alias_backend_checked(self: LambdaBackend, name: str, function_name: str, **rest: Any) -> Any:
    """Lambda refuses an alias update that names a RevisionId the alias no longer has."""
    wanted = getattr(_REQUEST, "revision", None)
    if wanted and self.get_alias(name, function_name).revision_id != wanted:
        raise JsonRESTError(
            "PreconditionFailedException",
            "The Revision Id provided does not match the latest Revision Id.",
        )
    return _alias_backend_update(self, name=name, function_name=function_name, **rest)


def _note_revision(environ: dict[str, Any]) -> None:
    """The RevisionId an alias update names, kept for the backend call that follows."""
    _REQUEST.revision = None
    if environ.get("REQUEST_METHOD") == "PUT" and ALIAS_PATH.match(environ.get("PATH_INFO", "")):
        size = int(environ.get("CONTENT_LENGTH") or 0)
        sent = environ["wsgi.input"].read(size)
        environ["wsgi.input"] = io.BytesIO(sent)
        try:
            _REQUEST.revision = json.loads(sent).get("RevisionId")
        except ValueError:
            return


LambdaAlias.update = _alias_update_with_new_revision
LambdaBackend.update_alias = _alias_backend_checked
_create_bucket = S3Response._bucket_response_put


def _bucket_with_tags(self: S3Response, request: Any, bucket_name: str, querystring: Any) -> Any:
    result = _create_bucket(self, request, bucket_name, querystring)
    if "lifecycle" in querystring:
        return 200, {"x-amz-transition-default-minimum-object-size": "all_storage_classes_128K"}, ""
    if not querystring and self.body:
        tags = (
            (xmltodict.parse(self.body).get("CreateBucketConfiguration") or {}).get("Tags") or {}
        ).get("Tag", [])
        tags = [tags] if isinstance(tags, dict) else tags
        if tags:
            bucket = self.backend.get_bucket(bucket_name)
            self.backend.tagger.tag_resource(bucket.arn, tags)
    return result


_head_bucket = S3Response.head_bucket


def _head_bucket_for_owner(self: S3Response) -> Any:
    """moto ignores ExpectedBucketOwner. S3 answers 403 when the bucket is another account's."""
    expected = self.headers.get("x-amz-expected-bucket-owner")
    if expected:
        try:
            owner = self.backend.get_bucket(self.bucket_name).account_id
        except Exception:
            return _head_bucket(self)
        if owner != expected:
            return 403, {}, ""
    return _head_bucket(self)


S3Response.head_bucket = _head_bucket_for_owner
_put_policy = S3Backend.put_bucket_policy
_get_policy = S3Backend.get_bucket_policy
INSECURE = {"Bool": {"aws:SecureTransport": "false"}}
_AS_SENT: dict[str, bytes] = {}


def _put_policy_over_http(self: S3Backend, bucket_name: str, policy: bytes) -> None:
    """moto reads a Deny with a Condition as an unconditional Deny. The stand-in speaks plain http
    to loopback, so the one condition infra uses, deny when not on TLS, is left out of what it
    enforces. The policy is read back as it was sent."""
    document = json.loads(policy)
    statements = document["Statement"]
    statements = [statements] if isinstance(statements, dict) else statements
    document["Statement"] = [s for s in statements if s.get("Condition") != INSECURE]
    _AS_SENT[bucket_name] = policy
    _put_policy(self, bucket_name, json.dumps(document).encode())


def _read_policy_as_sent(self: S3Backend, bucket_name: str) -> bytes | None:
    return _AS_SENT.get(bucket_name) if _get_policy(self, bucket_name) else None


S3Backend.put_bucket_policy = _put_policy_over_http
S3Backend.get_bucket_policy = _read_policy_as_sent
CONTROL = os.environ.get("STAND_IN_CONTROL_DIR")
HOLD_SECONDS = 300
_SCOPE = re.compile(r"Credential=[^/]+/[^/]+/[^/]+/([^/]+)/")
_dispatch = DomainDispatcherApplication.__call__


REST_ACTIONS = (
    ("lambda", "POST", re.compile(r"^/2015-03-31/functions/[^/]+/versions$"), "", "PublishVersion"),
    ("lambda", "GET", re.compile(r"^/2015-03-31/functions/[^/]+$"), "", "GetFunction"),
    ("lambda", "PUT", re.compile(r"^/2015-03-31/functions/[^/]+/code$"), "", "UpdateFunctionCode"),
    (
        "lambda",
        "PUT",
        re.compile(r"^/2015-03-31/functions/[^/]+/configuration$"),
        "",
        "UpdateFunctionConfiguration",
    ),
    ("lambda", "POST", re.compile(r"^/2015-03-31/functions/[^/]+/aliases$"), "", "CreateAlias"),
    ("lambda", "GET", re.compile(r"^/2015-03-31/functions/[^/]+/aliases/[^/]+$"), "", "GetAlias"),
    (
        "lambda",
        "PUT",
        re.compile(r"^/2015-03-31/functions/[^/]+/aliases/[^/]+$"),
        "",
        "UpdateAlias",
    ),
    ("s3", "PUT", re.compile(r"^/[^/]+/platform/terraform\.tfstate$"), "", "PutState"),
    ("s3", "POST", re.compile(r"^/[^/]+/artifacts/.+$"), "uploads", "CreateMultipartUpload"),
    ("s3", "PUT", re.compile(r"^/[^/]+/artifacts/.+$"), "partNumber", "UploadPart"),
    ("s3", "POST", re.compile(r"^/[^/]+/artifacts/.+$"), "uploadId", "CompleteMultipartUpload"),
    ("s3", "DELETE", re.compile(r"^/[^/]+/artifacts/.+$"), "uploadId", "AbortMultipartUpload"),
    (
        "lambda",
        "PUT",
        re.compile(r"^/2017-10-31/functions/[^/]+/concurrency$"),
        "",
        "PutFunctionConcurrency",
    ),
    ("s3", "GET", re.compile(r"^/[^/]+/settings/removing\.json$"), "", "GetMarker"),
    ("s3", "PUT", re.compile(r"^/[^/]+/settings/removing\.json$"), "", "PutMarker"),
    ("s3", "DELETE", re.compile(r"^/[^/]+/settings/removing\.json$"), "", "DeleteMarker"),
    ("s3", "PUT", re.compile(r"^/[^/]+/settings/commits\.json$"), "", "PutCommitsFile"),
    ("s3", "PUT", re.compile(r"^/[^/]+$"), "policy", "PutBucketPolicy"),
    ("s3", "PUT", re.compile(r"^/[^/]+$"), "tagging", "PutBucketTagging"),
    ("s3", "POST", re.compile(r"^/v20180820/tags/"), "", "TagResource"),
    ("s3", "GET", re.compile(r"^/v20180820/tags/"), "", "ListTagsForResource"),
)


INVOKE = re.compile(r"^/2015-03-31/functions/([^/]+)/invocations$")
OPERATION = re.compile(r"/operation/([A-Za-z0-9]+)$")
REFUSAL = {"refused": "no_run"}


def _rest_action(service: str, environ: dict[str, Any]) -> str:
    method, path = environ.get("REQUEST_METHOD", ""), environ.get("PATH_INFO", "")
    if service == "lambda" and method == "POST" and INVOKE.match(path):
        return "lambda:Invoke"
    if method == "POST" and (named := OPERATION.search(path)):
        return f"{service}:{named.group(1)}"
    query = environ.get("QUERY_STRING", "")
    for name, verb, pattern, needs, action in REST_ACTIONS:
        if service == name and method == verb and pattern.match(path) and needs in query:
            return f"{service}:{action}"
    return ""


def _action(environ: dict[str, Any]) -> str:
    """service:Action of a request, as the control files name it."""
    scope = _SCOPE.search(environ.get("HTTP_AUTHORIZATION", ""))
    service = scope.group(1) if scope else ""
    target = environ.get("HTTP_X_AMZ_TARGET")
    if target:
        return f"{service}:{target.rsplit('.', 1)[-1]}"
    length = int(environ.get("CONTENT_LENGTH") or 0)
    if environ.get("REQUEST_METHOD") == "POST" and length:
        body = environ["wsgi.input"].read(length)
        environ["wsgi.input"] = io.BytesIO(body)
        names = parse_qs(body.decode(errors="replace")).get("Action")
        if names:
            return f"{service}:{names[0]}"
    return _rest_action(service, environ)


_LOG_LOCK = threading.Lock()
_KEY = re.compile(r"Credential=([^/]+)/")
BODY_LIMIT = 1 << 16


def _record(environ: dict[str, Any], action: str) -> None:
    """One line per call in the control directory, so a test can say which calls reached the
    stand-in, with what access key, and whether any of them wrote. It never fails a request."""
    try:
        path = environ.get("PATH_INFO", "")
        if path.startswith("/moto-api"):
            return
        body = ""
        size = int(environ.get("CONTENT_LENGTH") or 0)
        if action.startswith(("ssm:Get", "cognito-idp:UpdateUserPool")) and 0 < size <= BODY_LIMIT:
            sent = environ["wsgi.input"].read(size)
            environ["wsgi.input"] = io.BytesIO(sent)
            body = sent.decode(errors="replace")
        key = _KEY.search(environ.get("HTTP_AUTHORIZATION", ""))
        line = json.dumps(
            {
                "method": environ.get("REQUEST_METHOD", ""),
                "path": path,
                "action": action,
                "body": body,
                "query": environ.get("QUERY_STRING", ""),
                "key": key.group(1) if key else "",
            }
        )
        with _LOG_LOCK, open(os.path.join(CONTROL or "", "calls.log"), "a") as handle:
            handle.write(line + "\n")
    except Exception:
        return


DENIED_QUERY = (
    "<ErrorResponse><Error><Type>Sender</Type><Code>AccessDenied</Code>"
    "<Message>denied</Message></Error><RequestId>1</RequestId></ErrorResponse>"
)
DENIED_S3 = (
    "<Error><Code>AccessDenied</Code><Message>denied</Message><RequestId>1</RequestId></Error>"
)


def _denied(action: str, environ: dict[str, Any], respond: Any) -> list[bytes]:
    """The answer of a profile that may not make this call, in the form the service uses."""
    if action.startswith("s3:"):
        kind, body, code = "application/xml", DENIED_S3, "403 Forbidden"
    elif action == "lambda:UpdateFunctionConfiguration":
        kind, code = "application/json", "403 Forbidden"
        body = json.dumps({"__type": "AccessDeniedException", "message": "denied"})
    elif environ.get("HTTP_X_AMZ_TARGET"):
        kind, code = "application/x-amz-json-1.0", "400 Bad Request"
        body = json.dumps({"__type": "AccessDeniedException", "message": "denied"})
    else:
        kind, body, code = "text/xml", DENIED_QUERY, "403 Forbidden"
    data = body.encode()
    respond(code, [("Content-Type", kind), ("Content-Length", str(len(data)))])
    return [data]


def _text(path: str) -> str:
    with open(path) as handle:
        return handle.read().strip()


def _invalid(respond: Any) -> list[bytes]:
    """The answer of a call whose settings the service refuses, in the JSON form."""
    data = json.dumps(
        {"__type": "InvalidParameterException", "message": "The settings do not go together."}
    ).encode()
    respond(
        "400 Bad Request",
        [("Content-Type", "application/x-amz-json-1.1"), ("Content-Length", str(len(data)))],
    )
    return [data]


def _unreadable(environ: dict[str, Any], respond: Any) -> list[bytes] | None:
    """A GET of any path that holds the text a test put in the control file `unreadable` fails
    with a server error, as a read that cannot be done does."""
    path = os.path.join(CONTROL or "", "unreadable")
    if environ.get("REQUEST_METHOD") != "GET" or not os.path.exists(path):
        return None
    with open(path) as handle:
        needle = handle.read().strip()
    if not needle or needle not in environ.get("PATH_INFO", ""):
        return None
    body = b"<Error><Code>InternalError</Code><Message>failed</Message></Error>"
    respond(
        "500 Internal Server Error",
        [("Content-Type", "application/xml"), ("Content-Length", str(len(body)))],
    )
    return [body]


def _answered(environ: dict[str, Any], respond: Any) -> list[bytes]:
    """The stand-in cannot run a function's code, so an invoke is answered with what a test set,
    or the token function's refusal for a run that does not exist."""
    name = INVOKE.match(environ.get("PATH_INFO", ""))
    body = json.dumps(REFUSAL).encode()
    path = os.path.join(CONTROL or "", f"answer-{name.group(1) if name else ''}")
    if os.path.exists(path):
        with open(path, "rb") as answer:
            body = answer.read()
    respond("200 OK", [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
    return [body]


PARTS_TO_DROP = "dropparts"


def _drop_this_part(environ: dict[str, Any]) -> bool:
    """The part numbers in the control file `dropparts` each lose the answer once, as a line that
    drops does, and are then taken out of the file."""
    path = os.path.join(CONTROL or "", PARTS_TO_DROP)
    number = parse_qs(environ.get("QUERY_STRING", "")).get("partNumber", [""])[0]
    with _LOG_LOCK:
        if not os.path.exists(path):
            return False
        with open(path) as handle:
            wanted = [n for n in handle.read().split(",") if n]
        if number not in wanted:
            return False
        wanted.remove(number)
        with open(path, "w") as handle:
            handle.write(",".join(wanted))
    return True


CODE_LIMIT = 4 * 1024 * 1024
TESTS_OWN_KEY = "testing"


def _too_big_for_the_owner(environ: dict[str, Any]) -> bool:
    """AWS closed the connection on the owner's UpdateFunctionCode with a 27 MB ZipFile in the
    request. The tests' own client, which sets up state, is not the owner's."""
    key = _KEY.search(environ.get("HTTP_AUTHORIZATION", ""))
    sent = int(environ.get("CONTENT_LENGTH") or 0)
    return sent > CODE_LIMIT and not (key and key.group(1) == TESTS_OWN_KEY)


def _is_named(path: str, sent: bytes, naming: str) -> bool:
    """True when whole path segments spell `naming`, or the JSON body's Name or FunctionName is it."""
    wanted, parts = naming.strip("/").split("/"), path.strip("/").split("/")
    if any(parts[i : i + len(wanted)] == wanted for i in range(len(parts))):
        return True
    try:
        body = json.loads(sent)
    except ValueError:
        return False
    return isinstance(body, dict) and naming in (body.get("Name"), body.get("FunctionName"))


def _names_what_is_held(environ: dict[str, Any], action: str) -> bool:
    """False when a test held only the calls that name some resource, and this one does not."""
    only = os.path.join(CONTROL or "", f"holdonly-{action}")
    if not os.path.exists(only):
        return True
    size = int(environ.get("CONTENT_LENGTH") or 0)
    sent = environ["wsgi.input"].read(size)
    environ["wsgi.input"] = io.BytesIO(sent)
    return _is_named(environ.get("PATH_INFO", ""), sent, _text(only))


def _controlled(self: DomainDispatcherApplication, environ: dict[str, Any], respond: Any) -> Any:
    """A test can hold a call until it removes its hold file, or have a call done and its answer
    dropped by closing the connection, to cut a create short at a known place."""
    action = _action(environ) if CONTROL else ""
    _note_revision(environ)
    if CONTROL:
        _record(environ, action)
    if action and os.path.exists(os.path.join(CONTROL or "", f"deny-{action}")):
        return _denied(action, environ, respond)
    if (
        environ.get("REQUEST_METHOD") == "PUT"
        and environ.get("PATH_INFO", "").endswith("/settings/platform.json")
        and os.path.exists(os.path.join(CONTROL or "", "deny-settings-write"))
    ):
        return _denied("s3:PutObject", environ, respond)
    if (failed := _unreadable(environ, respond)) is not None:
        return failed
    if action and os.path.exists(os.path.join(CONTROL or "", f"invalid-{action}")):
        return _invalid(respond)
    if action:
        hold = os.path.join(CONTROL or "", f"hold-{action}")
        spared = _KEY.search(environ.get("HTTP_AUTHORIZATION", ""))
        if os.path.exists(hold) and spared and _text(hold) == spared.group(1):
            return _dispatch(self, environ, respond)
        if os.path.exists(hold) and not _names_what_is_held(environ, action):
            return _dispatch(self, environ, respond)
        if os.path.exists(hold):
            open(os.path.join(CONTROL or "", f"held-{action}"), "w").close()
            deadline = time.monotonic() + HOLD_SECONDS
            while os.path.exists(hold) and time.monotonic() < deadline:
                time.sleep(0.05)
            if os.path.exists(os.path.join(CONTROL or "", f"abandon-{action}")):
                respond("503 Service Unavailable", [("Content-Length", "0")])
                return [b""]
        once = os.path.join(CONTROL or "", f"dropone-{action}")
        if os.path.exists(once):
            os.unlink(once)
            dropping = True
        elif action == "s3:UploadPart" and _drop_this_part(environ):
            dropping = True
        else:
            dropping = os.path.exists(os.path.join(CONTROL or "", f"drop-{action}"))
        if dropping:
            for _ in _dispatch(self, environ, lambda *a, **k: None):
                pass
            connection = environ.get("werkzeug.socket")
            if connection is not None:
                connection.shutdown(socket.SHUT_RDWR)
                connection.close()
            respond("200 OK", [("Content-Length", "0")])
            return [b""]
    if action == "lambda:Invoke":
        return _answered(environ, respond)
    if action == "lambda:UpdateFunctionCode" and _too_big_for_the_owner(environ):
        connection = environ.get("werkzeug.socket")
        if connection is not None:
            connection.shutdown(socket.SHUT_RDWR)
            connection.close()
        respond("200 OK", [("Content-Length", "0")])
        return [b""]
    return _dispatch(self, environ, respond)


_certificate_check = CertBundle.check


def _check_unless_unissued(self: CertBundle) -> None:
    """A file named unissued in the control directory keeps every certificate pending, as AWS
    does until the validation record is in DNS. A file named certificate-status holds an ARN and
    a status, which that certificate then reports, as after ACM gives up on it."""
    folder = CONTROL or ""
    forced = os.path.join(folder, "certificate-status")
    if os.path.exists(forced):
        arn, _, status = _text(forced).partition(" ")
        if arn == self.arn:
            self.status = status
            return
    if not os.path.exists(os.path.join(folder, "unissued")):
        _certificate_check(self)


DomainDispatcherApplication.__call__ = _controlled
CertBundle.check = _check_unless_unissued
DefaultCacheBehaviour.__init__ = _behaviour_init
ViewerCertificate.__init__ = _certificate_init_as_sent
LambdaFunction.__init__ = _function_init
LambdaFunction.get_configuration = _function_configuration
LambdaFunction.update_configuration = _function_update
_get_code = LambdaFunction.get_code


def _code_with_zero_reserved(self: LambdaFunction) -> dict[str, Any]:
    """GetFunction names a reserved concurrency of zero, which AWS does and moto leaves out."""
    found = _get_code(self)
    if self.reserved_concurrency is not None and not self.reserved_concurrency:
        found["Concurrency"] = {"ReservedConcurrentExecutions": 0}
    return found


LambdaFunction.get_code = _code_with_zero_reserved
S3Response._bucket_response_put = _bucket_with_tags


def _end_with_the_parent() -> None:
    """A test run that is killed cannot stop its server, so the server stops when it is left
    without the process that started it."""
    parent = os.getppid()
    while os.getppid() == parent:
        time.sleep(1)
    os._exit(0)


def _report_the_port(path: str) -> None:
    """Writes the bound port to `path` once the server listens, and puts it in MOTO_PORT, where
    moto looks for its own port and where main() leaves the 0 it was given."""
    announce = BaseWSGIServer.log_startup

    def log_startup(server: BaseWSGIServer) -> None:
        os.environ["MOTO_PORT"] = str(server.port)
        with open(f"{path}.part", "w") as written:
            written.write(str(server.port))
        os.replace(f"{path}.part", path)
        announce(server)

    BaseWSGIServer.log_startup = log_startup


if __name__ == "__main__":
    if port_file := os.environ.get("STAND_IN_PORT_FILE"):
        _report_the_port(port_file)
    threading.Thread(target=_end_with_the_parent, daemon=True).start()
    main(sys.argv[1:])
