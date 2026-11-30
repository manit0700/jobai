"""The effectiveness analytics against simulated application histories whose TRUE response rates are known: do the intervals cover the truth, does it claim differences that are not
there, does it find ones that are, and do recent, unverified and silent applications stay out of the rates?"""
import random
from datetime import datetime, timedelta, timezone

import pytest

from jobai import optimize, outcome_learning as L

NOW = datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)


def simulate(seed, truth, n_each, recent=0.2, unverified=0.1):
    """truth: {track: (p_interview, p_reject)}. Everything else stays silent. A share of applications is too recent to judge and a share has no evidence."""
    rng = random.Random(seed)
    jobs, i = [], 0
    for track, (pi, pr) in truth.items():
        for _ in range(n_each):
            i += 1
            u = rng.random()
            status = "Phone Screen" if u < pi else "Rejected" if u < pi + pr else "Applied"
            days = rng.randint(2, 18) if rng.random() < recent else rng.randint(22, 150)
            j = {"id": f"s{seed}-{i}", "status": status, "track": track, "ats": "greenhouse", "source": "SimplifyJobs", "applied_at": (NOW - timedelta(days=days)).isoformat(timespec="seconds"),
                 "resume_version": {"bank": "bankaaaaaaaa", "score": 80}, "resume_pdf": "r.pdf"}
            if rng.random() >= unverified:
                j["confirmation"] = {"kind": "page"}
            jobs.append(j)
    return jobs


def mature_verified(jobs):
    return [j for j in jobs if optimize.verified(j) and optimize.mature(j, NOW)]


def test_exclusions_recent_and_unverified_applications_never_enter_the_rates():
    jobs = simulate(1, {"A": (0.3, 0.1)}, 400)
    e = L.effectiveness(jobs, NOW)
    cohort = mature_verified(jobs)
    assert e["cohort_size"] == len(cohort) and e["by_category"]["A"]["n"] == len(cohort)
    assert e["counts"]["too_recent_to_judge"] == sum(1 for j in jobs if optimize.verified(j) and not optimize.mature(j, NOW))
    assert e["counts"]["interviews"] >= e["by_category"]["A"]["interviews"]                                # recent interviews are counted as events, never in the rate


def test_silence_is_counted_as_unknown_and_never_as_a_rejection():
    jobs = simulate(2, {"A": (0.1, 0.05)}, 500)
    e = L.effectiveness(jobs, NOW)
    b = e["by_category"]["A"]
    silent = sum(1 for j in mature_verified(jobs) if j["status"] == "Applied")
    assert b["unknown"] == silent and b["rejections"] == sum(1 for j in mature_verified(jobs) if j["status"] == "Rejected")
    assert b["rejections"] + b["interviews"] + b["unknown"] == b["n"]


def test_the_95_percent_intervals_cover_the_true_interview_rate_about_95_percent_of_the_time():
    truth = {"Backend": (0.12, 0.2), "AI": (0.06, 0.2)}
    hits = total = 0
    for seed in range(300):
        e = L.effectiveness(simulate(seed, truth, 150), NOW)
        for track, (pi, _) in truth.items():
            lo, hi = e["by_category"][track]["interview"]["ci"]
            hits += lo <= pi <= hi
            total += 1
    assert hits / total >= 0.92, hits / total                                  # Wilson intervals are slightly conservative at these sizes


def test_it_rarely_claims_a_difference_that_does_not_exist():
    truth = {"A": (0.10, 0.2), "B": (0.10, 0.2)}                               # identical true rates
    false_claims = 0
    for seed in range(300):
        e = L.effectiveness(simulate(seed, truth, 120), NOW)
        a, b = e["by_category"]["A"]["interview"], e["by_category"]["B"]["interview"]
        false_claims += a["ci"][0] > b["ci"][1] or b["ci"][0] > a["ci"][1]
    assert false_claims / 300 <= 0.05, false_claims / 300                      # non-overlapping intervals are a strict test


def test_it_finds_a_large_real_difference_with_enough_data_but_not_with_a_small_sample():
    truth = {"A": (0.25, 0.1), "B": (0.05, 0.1)}
    big = small = 0
    for seed in range(200):
        e = L.effectiveness(simulate(seed, truth, 250), NOW)
        a, b = e["by_category"]["A"]["interview"], e["by_category"]["B"]["interview"]
        big += a["ci"][0] > b["ci"][1]
        e2 = L.effectiveness(simulate(seed, truth, 25), NOW)
        a2, b2 = e2["by_category"]["A"], e2["by_category"]["B"]
        small += (a2["enough"] and b2["enough"])
    assert big / 200 >= 0.95
    assert small / 200 <= 0.5                                                  # with 25 applications each, most groups fall below the 30-application bar and are marked not enough


def test_a_biased_comparison_is_still_reported_only_as_an_association():
    """Category A is applied to bigger companies, which reply more for reasons unrelated to category. The analytics cannot see that, so it must not present the gap as causal."""
    e = L.effectiveness(simulate(7, {"A": (0.25, 0.1), "B": (0.05, 0.1)}, 250), NOW)
    assert "association" in e["reading_guide"] and "caused" in e["reading_guide"] and all(k in e for k in ("by_category", "by_resume_version", "by_source", "by_ats"))


@pytest.mark.parametrize("n,expect_enough", [(10, False), (29, False), (45, True)])
def test_the_not_enough_data_bar_is_applied_to_mature_verified_applications(n, expect_enough):
    jobs = simulate(3, {"A": (0.2, 0.1)}, 1, recent=0.0, unverified=0.0)[:1] * 0
    jobs = [{"id": f"m{i}", "status": "Applied", "track": "A", "applied_at": (NOW - timedelta(days=60)).isoformat(), "confirmation": {"kind": "page"}, "resume_pdf": "r"} for i in range(n)]
    assert L.effectiveness(jobs, NOW)["by_category"]["A"]["enough"] is expect_enough
