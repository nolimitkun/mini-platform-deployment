#!/usr/bin/env bash
# Local stand-in for the approval sensor: records the decision, then resumes the gate.
#   local/scripts/approve.sh <workflow> <security|prod> [approved|rejected] ["comment"]
#
# Both actions run AS the sensor's service account (onboarding-approver): it is the only
# identity allowed to resume (RBAC; the Argo UI is read-only) and to write approval-*
# records (ValidatingAdmissionPolicy). The human approver is recorded in the decision.
#
# 4-eyes: the approver is the current kubectl user and must differ from the submitter
# (workflows.argoproj.io/creator label). Locally both are usually the same admin, so
# set ALLOW_SELF_APPROVAL=1 to record the violation explicitly instead of failing.
set -euo pipefail
WF=$1 GATE=$2 DECISION=${3:-approved} COMMENT=${4:-}
NS=model-onboarding
SENSOR=(--as "system:serviceaccount:$NS:onboarding-approver")
[[ "$GATE" =~ ^(security|prod)$ ]] || { echo "gate must be security or prod" >&2; exit 2; }
[[ "$DECISION" =~ ^(approved|rejected)$ ]] || { echo "decision must be approved or rejected" >&2; exit 2; }

APPROVER="$(kubectl auth whoami -o jsonpath='{.status.userInfo.username}' 2>/dev/null || whoami)"
CREATOR="$(kubectl -n $NS get workflow "$WF" -o jsonpath='{.metadata.labels.workflows\.argoproj\.io/creator}' 2>/dev/null || true)"
# the creator label holds the submitter's name with label-unsafe characters replaced by "."
if [[ -n "$CREATOR" && "$CREATOR" == "$(sed 's/[^A-Za-z0-9_.-]/./g' <<<"$APPROVER")" ]]; then
  if [[ "${ALLOW_SELF_APPROVAL:-0}" != 1 ]]; then
    echo "4-eyes: approver is the submitter; refusing (ALLOW_SELF_APPROVAL=1 to override)" >&2; exit 1
  fi
  COMMENT="[self-approval, local run] $COMMENT"
fi

kubectl "${SENSOR[@]}" -n $NS create configmap "approval-$WF-$GATE" \
  --from-literal=decision="$DECISION" --from-literal=approver="$APPROVER" \
  --from-literal=comment="$COMMENT" --from-literal=timestamp="$(date -u +%FT%TZ)" \
  --dry-run=client -o yaml | kubectl "${SENSOR[@]}" apply -f -
argo "${SENSOR[@]}" resume -n $NS "$WF" --node-field-selector "displayName=wait"
echo "gate $GATE of $WF: $DECISION by $APPROVER (recorded and resumed by the approval sensor)"
