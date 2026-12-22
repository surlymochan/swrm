#!/usr/bin/env python3
"""Guardian stage 7: bounded automatic recovery planner (M48, #346).

Stages 1-6 (M42-M47, parent #215) observe health, decide admission,
gate every dispatch entry point and aggregate a recovery timeline.
The remaining #215 acceptance item is *bounded automatic responses*:
when a lane is down or work was blocked during a pause, recovery was
still a human reading the timeline and acting by hand.

This module is slice 1: a pure, plan-only planner. It consumes the
M47 timeline aggregate plus an explicit policy and emits a bounded
action plan. It executes nothing, writes nothing (except an explicit
``--out``), and never touches in-flight work.

Candidate actions:

- ``restart_lane`` -- a ``lane:`` subject whose current decision is
  ``pause_new`` with an open pause episode whose snapshot states
  include ``down``. A manually drained subject is never planned for
  restart and a drain is never cleared here.
- ``reschedule_unsent`` -- work that provably never went out: either
  dispatches blocked during a pause episode that has since closed
  (subject currently ``allow``), or explicit work items whose
  ``submission_state`` is ``unsent`` for a currently-allowed subject.

Hard guardrails:

- No policy, no actions: without an explicit policy dict the plan is
  empty (opt-in; default behaviour is byte-identical to today).
- The planner has no ``kill`` action at all; in-flight work is
  untouchable by construction.
- Work items with ``uncertain`` or ``in_flight`` submission state are
  never planned for reschedule; they are recorded as skipped.
- Every action carries a fingerprint (subject + action + episode
  start); the same fingerprint inside the cooldown window (per
  ``prior_actions``) is not re-planned -- no action storm.
- ``max_actions`` budget and ``per_subject_cap`` truncate the plan;
  truncation is counted in the output, never silent.
- Malformed timeline/policy/work-item input fails loud
  (``ValueError`` / CLI exit 2), never a silently empty plan.

Execution, ledger writes and real evidence are slice 2 (#348).
Stdlib only, no network, no LLM. No existing subcommand signature,
CLI name, bin path, ``OPENSWARM_*`` variable or SKILL contract
changes; this is a new standalone preview entry, like the timeline.
"""

import argparse
import hashlib
import json
import sys
import time

SCHEMA = "guardian-recovery-plan/1"
ACTIONS = ("reschedule_unsent", "restart_lane")
MAX_SUBJECTS = 1000
MAX_WORK_ITEMS = 10000
MAX_PRIOR_ACTIONS = 10000

MAX_PLAN_AGE_S = 86400

DEFAULT_POLICY = {
    "max_actions": 5,
    "cooldown_s": 900,
    "per_subject_cap": 2,
    "allowed_actions": list(ACTIONS),
    # M62: executor refuses plans older than this; a stale plan was
    # minted against a timeline that may no longer hold.
    "max_plan_age_s": 900,
}


def _num(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _fingerprint(subject, action, episode_started_at):
    raw = "%s|%s|%s" % (subject, action, episode_started_at)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def merge_policy(policy):
    """Validate an explicit policy dict; raise ValueError if malformed."""
    if not isinstance(policy, dict):
        raise ValueError("policy must be a JSON object")
    merged = dict(DEFAULT_POLICY)
    merged["allowed_actions"] = list(DEFAULT_POLICY["allowed_actions"])
    for key in ("max_actions", "per_subject_cap"):
        if key in policy:
            value = policy[key]
            if isinstance(value, bool) or not isinstance(value, int) \
                    or value < 0:
                raise ValueError("policy %s must be an int >= 0" % key)
            merged[key] = value
    if "cooldown_s" in policy:
        value = _num(policy["cooldown_s"])
        if value is None or value < 0:
            raise ValueError("policy cooldown_s must be a number >= 0")
        merged["cooldown_s"] = value
    if "max_plan_age_s" in policy:
        value = _num(policy["max_plan_age_s"])
        if value is None or value <= 0 or value > MAX_PLAN_AGE_S \
                or value != value or value in (float("inf"),):
            raise ValueError(
                "policy max_plan_age_s must be a finite number in "
                "(0, %d]" % MAX_PLAN_AGE_S)
        merged["max_plan_age_s"] = value
    if "allowed_actions" in policy:
        allowed = policy["allowed_actions"]
        if not isinstance(allowed, list) or not allowed or \
                any(action not in ACTIONS for action in allowed):
            raise ValueError(
                "policy allowed_actions must be a non-empty subset of %s"
                % (list(ACTIONS),))
        merged["allowed_actions"] = list(allowed)
    return merged


def _validate_timeline(timeline):
    if not isinstance(timeline, dict):
        raise ValueError("timeline must be a JSON object")
    subjects = timeline.get("subjects")
    if not isinstance(subjects, list):
        raise ValueError("timeline subjects must be a list")
    if len(subjects) > MAX_SUBJECTS:
        raise ValueError("timeline subjects exceed cap %d" % MAX_SUBJECTS)
    for item in subjects:
        if not isinstance(item, dict) or not item.get("subject"):
            raise ValueError("timeline subject entry malformed: %r" % (item,))
        if not isinstance(item.get("pause_episodes", []), list):
            raise ValueError(
                "timeline subject %s pause_episodes must be a list"
                % item["subject"])
    return subjects


def _validate_work_items(work_items):
    if work_items is None:
        return []
    if not isinstance(work_items, list):
        raise ValueError("work_items must be a list")
    if len(work_items) > MAX_WORK_ITEMS:
        raise ValueError("work_items exceed cap %d" % MAX_WORK_ITEMS)
    for item in work_items:
        if not isinstance(item, dict) or not item.get("subject") \
                or not item.get("id"):
            raise ValueError("work item malformed: %r" % (item,))
        if item.get("submission_state") not in (
                "unsent", "uncertain", "in_flight", "sent"):
            raise ValueError(
                "work item %s submission_state invalid: %r"
                % (item["id"], item.get("submission_state")))
    return work_items


def _prior_fingerprints(prior_actions):
    """Map fingerprint -> latest planned/executed epoch from prior plans."""
    latest = {}
    if prior_actions is None:
        return latest
    if not isinstance(prior_actions, list):
        raise ValueError("prior_actions must be a list")
    if len(prior_actions) > MAX_PRIOR_ACTIONS:
        raise ValueError("prior_actions exceed cap %d" % MAX_PRIOR_ACTIONS)
    for entry in prior_actions:
        if not isinstance(entry, dict) or not entry.get("fingerprint"):
            raise ValueError("prior action malformed: %r" % (entry,))
        ts = _num(entry.get("executed_at"))
        if ts is None:
            ts = _num(entry.get("planned_at"))
        if ts is None:
            raise ValueError(
                "prior action %s has no planned_at/executed_at"
                % entry["fingerprint"])
        fingerprint = entry["fingerprint"]
        if fingerprint not in latest or ts > latest[fingerprint]:
            latest[fingerprint] = ts
    return latest


def _candidates(subjects, work_items, allowed):
    """Yield (candidate, skipped) lists before cooldown/budget bounds."""
    candidates = []
    skipped = []
    by_subject = {item["subject"]: item for item in subjects}

    for item in subjects:
        subject = item["subject"]
        episodes = item.get("pause_episodes") or []
        open_episodes = [e for e in episodes
                         if isinstance(e, dict) and e.get("open")]
        drained = any(
            "drained" in (e.get("snapshot_states") or [])
            for e in episodes if isinstance(e, dict))

        if "restart_lane" in allowed and open_episodes:
            episode = open_episodes[-1]
            states = episode.get("snapshot_states") or []
            if drained:
                skipped.append({
                    "subject": subject, "action": "restart_lane",
                    "reason": "manual drain in effect; never planned, "
                              "drain never cleared here",
                })
            elif not subject.startswith("lane:"):
                skipped.append({
                    "subject": subject, "action": "restart_lane",
                    "reason": "subject is not a lane",
                })
            elif item.get("current_decision") != "pause_new":
                skipped.append({
                    "subject": subject, "action": "restart_lane",
                    "reason": "current decision is not pause_new",
                })
            elif "down" not in states:
                skipped.append({
                    "subject": subject, "action": "restart_lane",
                    "reason": "open episode snapshot states %r do not "
                              "include down" % (states,),
                })
            else:
                candidates.append({
                    "subject": subject,
                    "action": "restart_lane",
                    "fingerprint": _fingerprint(
                        subject, "restart_lane", episode.get("started_at")),
                    "reason": "lane down with open pause episode since %s; "
                              "%d dispatch(es) blocked meanwhile"
                              % (episode.get("started_at"),
                                 episode.get("blocked") or 0),
                    "evidence": {
                        "episode_started_at": episode.get("started_at"),
                        "snapshot_states": list(states),
                        "blocked": episode.get("blocked") or 0,
                        "bypassed": episode.get("bypassed") or 0,
                    },
                })

        if "reschedule_unsent" in allowed and \
                item.get("current_decision") == "allow":
            for episode in episodes:
                if not isinstance(episode, dict) or episode.get("open"):
                    continue
                blocked = episode.get("blocked") or 0
                if blocked <= 0:
                    continue
                candidates.append({
                    "subject": subject,
                    "action": "reschedule_unsent",
                    "fingerprint": _fingerprint(
                        subject, "reschedule_unsent",
                        episode.get("started_at")),
                    "reason": "%d dispatch(es) blocked during pause "
                              "episode %s..%s were never sent and the "
                              "subject has recovered"
                              % (blocked, episode.get("started_at"),
                                 episode.get("ended_at")),
                    "evidence": {
                        "episode_started_at": episode.get("started_at"),
                        "episode_ended_at": episode.get("ended_at"),
                        "blocked": blocked,
                    },
                })

    for work in work_items:
        subject = work["subject"]
        state = work["submission_state"]
        if state in ("uncertain", "in_flight"):
            skipped.append({
                "subject": subject, "action": "reschedule_unsent",
                "work_item": work["id"],
                "reason": "submission_state %s; never rescheduled" % state,
            })
            continue
        if state != "unsent" or "reschedule_unsent" not in allowed:
            continue
        item = by_subject.get(subject)
        if item is None:
            skipped.append({
                "subject": subject, "action": "reschedule_unsent",
                "work_item": work["id"],
                "reason": "unknown subject; not in timeline",
            })
            continue
        if item.get("current_decision") != "allow":
            skipped.append({
                "subject": subject, "action": "reschedule_unsent",
                "work_item": work["id"],
                "reason": "subject current decision is %r, not allow"
                          % (item.get("current_decision"),),
            })
            continue
        candidates.append({
            "subject": subject,
            "action": "reschedule_unsent",
            "fingerprint": _fingerprint(
                subject, "reschedule_unsent", "work:%s" % work["id"]),
            "reason": "work item %s provably unsent and subject "
                      "currently allowed" % work["id"],
            "evidence": {"work_item": work["id"],
                         "submission_state": "unsent"},
        })

    candidates.sort(key=lambda c: (c["subject"], c["action"],
                                   c["fingerprint"]))
    return candidates, skipped


def plan_recovery(timeline, policy=None, now=None, prior_actions=None,
                  work_items=None):
    """Build a bounded recovery action plan. Pure; executes nothing.

    ``policy=None`` is the opt-in default: an empty plan. Malformed
    input raises ``ValueError`` (fail loud).
    """
    if now is None:
        now = time.time()
    subjects = _validate_timeline(timeline)
    items = _validate_work_items(work_items)
    prior = _prior_fingerprints(prior_actions)

    if policy is None:
        return {
            "schema": SCHEMA,
            "generated_at": now,
            "policy": None,
            "actions": [],
            "skipped": [],
            "truncated": 0,
            "counts": {"candidates": 0, "planned": 0, "skipped": 0},
            "note": "no policy configured; opt-in planner emits no "
                    "actions by default",
        }
    merged = merge_policy(policy)
    candidates, skipped = _candidates(subjects, items,
                                      merged["allowed_actions"])

    actions = []
    per_subject = {}
    truncated = 0
    for candidate in candidates:
        fingerprint = candidate["fingerprint"]
        last = prior.get(fingerprint)
        if last is not None and now - last < merged["cooldown_s"]:
            skipped.append({
                "subject": candidate["subject"],
                "action": candidate["action"],
                "fingerprint": fingerprint,
                "reason": "same fingerprint planned %.0fs ago, inside "
                          "cooldown %.0fs" % (now - last,
                                               merged["cooldown_s"]),
            })
            continue
        if per_subject.get(candidate["subject"], 0) >= \
                merged["per_subject_cap"]:
            truncated += 1
            skipped.append({
                "subject": candidate["subject"],
                "action": candidate["action"],
                "fingerprint": fingerprint,
                "reason": "per_subject_cap %d reached"
                          % merged["per_subject_cap"],
            })
            continue
        if len(actions) >= merged["max_actions"]:
            truncated += 1
            skipped.append({
                "subject": candidate["subject"],
                "action": candidate["action"],
                "fingerprint": fingerprint,
                "reason": "max_actions budget %d exhausted"
                          % merged["max_actions"],
            })
            continue
        per_subject[candidate["subject"]] = \
            per_subject.get(candidate["subject"], 0) + 1
        planned = dict(candidate)
        planned["planned_at"] = now
        actions.append(planned)

    return {
        "schema": SCHEMA,
        "generated_at": now,
        "policy": merged,
        "actions": actions,
        "skipped": skipped,
        "truncated": truncated,
        "counts": {"candidates": len(candidates),
                   "planned": len(actions),
                   "skipped": len(skipped)},
    }


def _load_json(path, what):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Guardian stage 7 recovery planner (plan-only, "
                    "executes nothing)")
    parser.add_argument("--timeline", required=True,
                        help="M47 timeline JSON path")
    parser.add_argument("--policy",
                        help="explicit recovery policy JSON (optional; "
                             "without it the plan is empty)")
    parser.add_argument("--prior",
                        help="prior actions JSON list for cooldown dedup")
    parser.add_argument("--work-items",
                        help="work items JSON list with submission_state")
    parser.add_argument("--now", type=float,
                        help="epoch seconds override (testing)")
    parser.add_argument("--dry-run", action="store_true",
                        help="accepted for contract clarity; this tool "
                             "only ever plans, never executes")
    parser.add_argument("--out", help="also write the plan JSON here")
    args = parser.parse_args(argv)

    try:
        timeline = _load_json(args.timeline, "timeline")
        policy = _load_json(args.policy, "policy") if args.policy else None
        prior = _load_json(args.prior, "prior") if args.prior else None
        items = _load_json(args.work_items, "work-items") \
            if args.work_items else None
        plan = plan_recovery(timeline, policy=policy, now=args.now,
                             prior_actions=prior, work_items=items)
    except (OSError, ValueError) as error:
        print(json.dumps({"schema": SCHEMA, "error": str(error)},
                         sort_keys=True))
        return 2
    text = json.dumps(plan, indent=2, sort_keys=True)
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(text + "\n")
        except OSError as error:
            print(json.dumps({"schema": SCHEMA, "error": str(error)},
                             sort_keys=True))
            return 2
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
