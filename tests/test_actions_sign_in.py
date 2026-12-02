"""An ask's ``# Run:`` lines sign in before they run AWS (alpha-engine-config-I15227).

Brian 2026-12-02 19:51Z pasted the first ``# Run:`` line of aec#15227
(``aws iam create-policy --profile ne-admin ...``) and it failed with "The SSO
session associated with this profile has expired": "the command should be
exactly what I need to run!!!". A row whose lines run AWS under a named
profile with no earlier sign-in to it is not his step; it waits with the
agents and says which sign-in line is missing.
"""
from __future__ import annotations

from console.index import actions
from console.render import html as render_html

from tests.test_actions import _index, _issue

ASK = ("**Ask:** paste these lines in order into a terminal in your nous-ergon-ops checkout. "
       "ops#2722 and ops#2731 have both merged.\n\n")
STEPS = (
    "# Run: git checkout main && git pull\n"
    "# Run: aws iam create-policy --profile ne-admin --region us-east-1 --policy-name x "
    "--policy-document file://infrastructure/iam/_managed/x.json\n"
    "# Run: aws iam attach-role-policy --profile ne-admin --region us-east-1 "
    "--role-name alpha-engine-dashboard-role --policy-arn arn:aws:iam::1:policy/x\n"
    "# Run: AWS_PROFILE=ne-admin AWS_REGION=us-east-1 bash "
    "infrastructure/lambdas/alpha-engine-codex-chain-liveness/deploy.sh --bootstrap\n")
TAIL = "\nUntil the two attaches run, iam-drift-check stays red.\n\nOwner: cipher813\nDue: 2026-12-03\n"
#: aec#15227 as filed: raw AWS commands, no sign-in line.
OLD_BODY = ASK + STEPS + TAIL
#: aec#15227 as fixed: the first line signs in.
FIXED_BODY = ASK + "# Run: aws sso login --profile ne-admin\n" + STEPS + TAIL
#: The kit wrapper's run line (nous-ergon-ops scripts/operator/build_wrapper.py::run_line).
KIT_LINE = ('cd ~ && { aws sts get-caller-identity --profile ne-admin >/dev/null 2>&1 || '
            '{ echo "BROWSER SIGN-IN: PROD (ne-admin) -> sign in as cipher813"; '
            'aws sso login --profile ne-admin; }; } && '
            'aws s3 cp s3://alpha-engine-research/ops/daily-summaries/run-rotate-key.sh '
            '~/run-rotate-key.sh --profile ne-admin --region us-east-1 && bash ~/run-rotate-key.sh')
KIT_BODY = ASK + f"# Run: {KIT_LINE}\n\nPREFLIGHT: PASS run-rotate-key\n" + TAIL
MISSING = "starts an AWS command without `aws sso login --profile ne-admin` first"


def _found(body):
    idx, _ = _index(issues=[_issue(5, labels=("gate:operator",), body=body)])
    return idx, actions.listing(idx)


def test_aec15227_as_filed_is_not_brians_step():
    idx, found = _found(OLD_BODY)
    assert found.actions[0].sign_in_gap == MISSING
    assert not found.steps and [a.number for a in found.not_ready] == [5]
    page = render_html.actions_page(idx)
    assert f"Not yours yet: the issue {MISSING}" in page
    assert render_html.action_section(idx, found.actions[0]) == "agents"


def test_aec15227_fixed_with_a_sign_in_first_is_brians_step():
    _, found = _found(FIXED_BODY)
    assert found.actions[0].sign_in_gap == ""
    assert [a.number for a in found.steps] == [5] and not found.not_ready


def test_the_kit_run_line_signs_itself_in():
    assert actions.run_lines(KIT_BODY) == (KIT_LINE,)
    _, found = _found(KIT_BODY)
    assert found.actions[0].sign_in_gap == ""
    assert [a.number for a in found.steps] == [5] and not found.not_ready


def test_a_body_with_no_aws_commands_is_unchanged():
    body = ASK + "# Run: env -u GH_TOKEN gh api repos/acme/x/actions/variables -X POST -f name=A\n" + TAIL
    _, found = _found(body)
    assert found.actions[0].sign_in_gap == ""
    assert [a.number for a in found.steps] == [5]
    _, found = _found("**Ask:** Close ops#2663 without merging.\n\nOwner: x")
    assert found.actions[0].sign_in_gap == "" and [a.number for a in found.steps] == [5]


def test_the_sign_in_must_come_first_and_name_the_same_profile():
    gap = actions.sign_in_gap
    assert gap(("aws s3 ls --profile ne-admin", "aws sso login --profile ne-admin")) == MISSING
    assert gap(("aws sso login --profile ne-dev", "aws s3 ls --profile=ne-admin")) == MISSING
    assert gap(("AWS_PROFILE=ne-admin bash deploy.sh",)) == MISSING
    assert gap(("aws sso login --profile ne-admin && aws s3 ls --profile ne-admin",)) == ""
    assert gap(("aws sso login --profile=ne-admin", "export AWS_PROFILE=ne-admin")) == ""
    # The console's own `complete` form counts as a sign-in.
    assert gap((actions.complete("aws s3 ls --profile ne-admin"),)) == ""
    assert gap(("aws s3 ls", "gh api repos/acme/x")) == ""


def test_an_aws_profile_prefix_in_a_command_block_is_signed_in_too():
    out = actions.complete("AWS_PROFILE=ne-admin bash deploy.sh --bootstrap")
    assert "aws sso login --profile ne-admin" in out
    assert actions.sign_in_gap((out,)) == ""
    assert actions.logins("AWS_PROFILE=ne-admin bash x.sh") == ("PROD login (user cipher813)",)
