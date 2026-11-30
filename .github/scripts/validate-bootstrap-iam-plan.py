#!/usr/bin/env python3
"""Fail closed unless a saved bootstrap plan changes exactly three approved policy documents."""
import json
import sys

EXPECTED = {
    "aws_iam_role_policy.github_development_terraform_plan_read": "terraform-plan-aws-read-only",
    "aws_iam_policy.github_development_terraform_apply_edge": "pcrp-GitHubDevelopmentTerraformApplyEdge",
    "aws_iam_policy.github_development_terraform_apply_observability_audit": "pcrp-GitHubDevelopmentTerraformApplyObservabilityAudit",
}
PLAN_READ = "aws_iam_role_policy.github_development_terraform_plan_read"
BRIDGE = "aws_iam_role.github_development_deployment"
TEMP_POLICY = "PCRPTemporaryBootstrapIamRemediation"


def fail(message):
    raise SystemExit(f"Bootstrap plan rejected: {message}")


def policy_document(raw):
    if not isinstance(raw, str):
        fail("policy document is absent or unknown")
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        fail("policy document is not valid JSON")
    if not isinstance(value, dict) or "Statement" not in value:
        fail("policy document does not contain Statement")
    return value


def statement_map(document):
    statements = document["Statement"]
    if not isinstance(statements, list):
        statements = [statements]
    result = {}
    for statement in statements:
        if not isinstance(statement, dict) or not statement.get("Sid"):
            return None
        sid = statement["Sid"]
        if sid in result:
            return None
        result[sid] = statement
    return result


try:
    plan = json.load(sys.stdin)
except (TypeError, ValueError):
    fail("cannot parse Terraform plan JSON")

if str(plan.get("format_version", "")).split(".")[0] != "1":
    fail("unsupported plan JSON format")
if plan.get("errored", False) or plan.get("applyable", True) is False:
    fail("plan is errored or not applyable")
if plan.get("complete", True) is False or plan.get("deferred_changes"):
    fail("plan is incomplete or contains deferred changes")
if len(sys.argv) != 2 or not sys.argv[1].isdigit() or len(sys.argv[1]) != 12:
    fail("expected a 12-digit AWS account ID")
account_id = sys.argv[1]

def normalize_statement(statement):
    if not isinstance(statement, dict):
        fail("invalid policy statement")
    result = dict(statement)
    for key in ("Action", "Resource"):
        if key in result:
            value = result[key]
            if isinstance(value, str):
                value = [value]
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                fail("invalid action or resource list")
            result[key] = sorted(value)
    return result


def allow(sid, actions, resource):
    return normalize_statement({"Sid": sid, "Effect": "Allow", "Action": actions, "Resource": resource})


amp = allow("ReadAmpLoggingConfiguration", ["aps:DescribeLoggingConfiguration"],
            f"arn:aws:aps:us-east-1:{account_id}:workspace/*")
alb = allow("ReadDevelopmentAlbWebAcl", ["elasticloadbalancing:GetLoadBalancerWebACL"],
            f"arn:aws:elasticloadbalancing:us-east-1:{account_id}:loadbalancer/app/prod-reliability-development-alb/*")
waf = allow("ReadRegionalWafAssociation", ["wafv2:GetWebACLForResource", "wafv2:GetWebACL"],
            f"arn:aws:wafv2:us-east-1:{account_id}:regional/webacl/*/*")
ADDITIONS = {
    PLAN_READ: [amp, alb],
    "aws_iam_policy.github_development_terraform_apply_edge": [waf],
    "aws_iam_policy.github_development_terraform_apply_observability_audit": [amp],
}

seen = set()
for resource in plan.get("resource_changes", []):
    if resource.get("mode") != "managed":
        continue
    change = resource.get("change", {})
    address = resource.get("address", "<unknown>")
    if resource.get("previous_address") or change.get("importing") or resource.get("deposed"):
        fail(f"unexpected move, import or deposed instance: {address}")
    actions = change.get("actions")
    if actions == ["no-op"]:
        continue
    if actions != ["update"] or address not in EXPECTED or address in seen:
        fail(f"unexpected managed resource action: {address} {actions}")
    before, after = change.get("before"), change.get("after")
    if not isinstance(before, dict) or not isinstance(after, dict):
        fail(f"missing before/after values: {address}")
    name = EXPECTED[address]
    if before.get("name") != name or after.get("name") != name:
        fail(f"unexpected policy name: {address}")
    if address == PLAN_READ:
        role = "pcrp-GitHubDevelopmentTerraformPlan"
        if resource.get("type") != "aws_iam_role_policy" or any(v.get("role") != role for v in (before, after)):
            fail(f"unexpected inline policy identity: {address}")
        fields = ("id", "name", "name_prefix", "role")
        if any(v.get("id") != f"{role}:{name}" for v in (before, after)):
            fail(f"unexpected inline policy ID: {address}")
    else:
        arn = f"arn:aws:iam::{account_id}:policy/{name}"
        if resource.get("type") != "aws_iam_policy" or any(v.get("arn") != arn for v in (before, after)):
            fail(f"unexpected managed policy ARN: {address}")
        fields = ("arn", "name", "name_prefix", "path", "description", "tags", "tags_all")
    if change.get("replace_paths"):
        fail(f"unexpected replacement path: {address}")
    unknown = change.get("after_unknown", {})
    for field in (*fields, "policy"):
        if unknown.get(field):
            fail(f"unknown value for {address}.{field}")
    for field in fields:
        if before.get(field) != after.get(field):
            fail(f"non-policy attribute changed: {address}.{field}")
    old, new = policy_document(before.get("policy")), policy_document(after.get("policy"))
    if {k:v for k,v in old.items() if k != "Statement"} != {k:v for k,v in new.items() if k != "Statement"}:
        fail(f"document metadata changed: {address}")
    old_sids, new_sids = statement_map(old), statement_map(new)
    if old_sids is None or new_sids is None:
        fail(f"policy statements lack unique SIDs: {address}")
    expected = {sid: normalize_statement(value) for sid,value in old_sids.items()}
    for addition in ADDITIONS[address]:
        sid = addition["Sid"]
        if sid in expected:
            fail(f"unexpected existing recovery SID: {address}.{sid}")
        expected[sid] = addition
    if expected != {sid: normalize_statement(value) for sid,value in new_sids.items()}:
        fail(f"policy diff is not exactly the approved read-only additions: {address}")
    # IAM counts policy characters excluding whitespace.
    if address != PLAN_READ and len(json.dumps(new, separators=(",", ":"), ensure_ascii=True)) > 6144:
        fail(f"IAM managed policy size limit exceeded: {address}")
    seen.add(address)
    print(f"ALLOW update: {address} ({name})")
    print("  Added statement SIDs: " + ", ".join(a["Sid"] for a in ADDITIONS[address]))

if seen != set(EXPECTED):
    fail("expected exactly three policy updates; missing: " + ", ".join(sorted(set(EXPECTED) - seen)))

# Report every drift entry before checking any individual entry. Never print
# policy documents or raw state values to a public workflow log.
managed_changes = {
    r["address"]: r for r in plan.get("resource_changes", [])
    if r.get("mode") == "managed" and not r.get("deposed")
}
permanent_roles = {
    "aws_iam_role.github_development_terraform_plan": "pcrp-GitHubDevelopmentTerraformPlan",
    "aws_iam_role.github_development_terraform_apply": "pcrp-GitHubDevelopmentTerraformApply",
    "aws_iam_role.github_development_ecr_publisher": "pcrp-GitHubDevelopmentEcrPublisher",
    "aws_iam_role.github_development_ecs_release": "pcrp-GitHubDevelopmentEcsRelease",
}


def changed_fields(before, after):
    return {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}


def canonical(value):
    # IAM policy arrays describe sets; normalize their order for comparison.
    if isinstance(value, dict):
        return {k: canonical(v) for k, v in value.items()}
    if isinstance(value, list):
        return sorted((canonical(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True))
    return value


def inline_map(items):
    result = {}
    for item in items or []:
        name = item.get("name")
        if not name or name in result:
            fail("missing or duplicate inline-policy name")
        result[name] = canonical(policy_document(item.get("policy")))
    return result


def verify_permanent_role_drift(address, change):
    before, after = change.get("before"), change.get("after")
    if change.get("actions") != ["update"] or not isinstance(before, dict) or not isinstance(after, dict):
        fail(f"unexpected role drift action: {address}")
    name = permanent_roles[address]
    arn = f"arn:aws:iam::{account_id}:role/{name}"
    if any(v.get("name") != name or v.get("arn") != arn for v in (before, after)):
        fail(f"unexpected role identity: {address}")
    role_change = managed_changes.get(address, {}).get("change", {})
    if role_change.get("actions") != ["no-op"]:
        fail(f"role is not an unchanged managed resource: {address}")
    fields = changed_fields(before, after)
    if not fields or fields - {"inline_policy", "managed_policy_arns"}:
        fail(f"unapproved role drift fields: {address}: {', '.join(sorted(fields))}")
    expected_inline = {}
    expected_attached = set()
    for resource in managed_changes.values():
        kind = resource.get("type")
        if kind not in {"aws_iam_role_policy", "aws_iam_role_policy_attachment"}:
            continue
        association = resource.get("change", {})
        values = association.get("before") or {}
        if values.get("role") != name:
            continue
        if association.get("actions") != ["no-op"] and resource["address"] != PLAN_READ:
            fail(f"association is not unchanged: {resource['address']}")
        if kind == "aws_iam_role_policy":
            policy_name = values.get("name")
            if not policy_name or policy_name in expected_inline:
                fail(f"missing or duplicate managed inline policy: {address}")
            expected_inline[policy_name] = canonical(policy_document(values.get("policy")))
        else:
            policy_arn = values.get("policy_arn")
            if not isinstance(policy_arn, str) or not policy_arn:
                fail(f"unknown managed policy ARN: {address}")
            expected_attached.add(policy_arn)
    if "inline_policy" in fields and inline_map(after.get("inline_policy")) != expected_inline:
        fail(f"live inline policies differ from unchanged Terraform-managed policies: {address}")
    # The development root, not bootstrap, owns the runtime policy attachment.
    # Its exact attachment was created in the recorded development Apply incident.
    if name == "pcrp-GitHubDevelopmentEcsRelease":
        expected_attached.add(f"arn:aws:iam::{account_id}:policy/pcrp-GitHubDevelopmentEcsReleaseRuntime")
    if "managed_policy_arns" in fields and set(after.get("managed_policy_arns") or []) != expected_attached:
        fail(f"live managed attachments differ from approved Terraform-managed attachments: {address}")
    print(f"NOTICE: verified separately managed policy association drift: {address}")


for resource in plan.get("resource_drift", []):
    if resource.get("mode") != "managed":
        continue
    change = resource.get("change", {})
    before, after = change.get("before"), change.get("after")
    fields = sorted(changed_fields(before, after)) if isinstance(before, dict) and isinstance(after, dict) else ["<missing before/after>"]
    print(f"DRIFT: {resource.get('address')} actions={change.get('actions')} fields={', '.join(fields)}", flush=True)

# An out-of-band, temporary inline policy may be reflected as bridge-role drift.
# Other drift is accepted only for verified, separately managed role associations.
for resource in plan.get("resource_drift", []):
    if resource.get("mode") != "managed":
        continue
    change = resource.get("change", {})
    if change.get("actions") == ["no-op"]:
        continue
    address = resource.get("address", "<unknown>")
    if address in permanent_roles:
        verify_permanent_role_drift(address, change)
        continue
    if address != BRIDGE or change.get("actions") != ["update"]:
        fail(f"unexpected managed resource drift: {address}")
    before, after = change.get("before"), change.get("after")
    if not isinstance(before, dict) or not isinstance(after, dict):
        fail("bridge role drift lacks before/after values")
    if {k: v for k, v in before.items() if k != "inline_policy"} != {k: v for k, v in after.items() if k != "inline_policy"}:
        fail("bridge role drift changes something other than inline_policy")
    old_inline = before.get("inline_policy") or []
    new_inline = after.get("inline_policy") or []
    allowed_previous = {TEMP_POLICY, "PCRPTemporaryBootstrapIamTransition", "pcrp-temporary-bootstrap-dns-transition"}
    if (
        len(old_inline) > 1
        or any(p.get("name") not in allowed_previous for p in old_inline)
        or len(new_inline) != 1
        or new_inline[0].get("name") != TEMP_POLICY
    ):
        fail("bridge role drift is not an approved temporary inline-policy transition")
    print("NOTICE: approved temporary inline-policy transition in bridge drift")

print("PASS: exactly three existing IAM policy document updates; no other managed resource changes.")
