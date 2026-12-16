"""Experiment I: the domain-pivot estimator of Boeken, Zoeter and Mooij (CLeaR 2024) against the policy term.

Boeken et al. identify E[Y | X, do(D=d)] in a target domain from a source domain when {X, Z} is a
"domain pivot" (Y independent of D given X, Z) and the target's (X, Z) law is absolutely continuous
with respect to the source's. With Z = A (the logged action) their repeated regression is a
g-formula: fit E[Y | X, A] on the source, then average the fitted values over the target's (X, A).

Applied to the policy term of the proposed decomposition,
    Delta_pi = R_e1(f; pi1) - R_e1(f; pi0),   R(f; pi) = E[ r^2 + (1 - 2 r) E[Y | X, A ~ pi] ],
it can be run with two source domains:

  cross   source = pre-deployment period e0 (the epoch is the domain; their T1 direction).
          Needs the outcome mechanism given (X, A) to be the same in both periods, and treated
          pre-deployment patients in the alert-only region (positivity).
  within  source = deployed arm of the post-deployment period e1; target (X, A) under pi0 from
          standard care's known response probabilities (their "shadow agent").
          Needs only that the logged covariates capture the treatment decision.

Each with a correctly specified logistic outcome model and a flexible one (gradient boosting),
because a parametric model can extrapolate across a positivity gap only by its functional form.
The randomised-arm estimate of the proposed decomposition is computed on the same samples.
Neither pivot estimator gives the exogenous split; the arm estimator gives both.
"""
from __future__ import annotations

import argparse
import itertools
from pathlib import Path
import sys

import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import seed_block, summarize, write_json
from dgp import mu_of, p_treat, p_y1, r_hat
from merged import E3, SCEN, make_cfg, sample_po, truth_E3_decomp

PLAYERS = ("X", "pi", "Y")
EXPERIMENT = 9
ROWS = (("S3", dict(SCEN["S3"])),
        ("S3, eps=0", dict(SCEN["S3"], eps=0.0)),
        ("S4", dict(SCEN["S4"])),
        # S4's +0.6 outcome shift happens to leave the Brier-scale policy term almost unchanged
        # (-0.1%), so it cannot reveal a violated pivot; a shift of -0.6 changes it by +12.5%.
        ("S4, outcome shift -0.6", dict(SCEN["S4"], dy=-0.6)))


def truth_values_expected(cfg, n, seed):
    """Coalition values of the expected Brier score, common covariate draws across coalitions."""
    rng = np.random.default_rng(seed)
    base = rng.normal(size=(n, cfg.d))
    out = {}
    for k in range(4):
        for S in itertools.combinations(PLAYERS, k):
            S = frozenset(S)
            x = base + mu_of(cfg, None, S)
            q0 = p_y1(cfg, x, np.zeros(n), "Y" in S)
            q1 = p_y1(cfg, x, np.ones(n), "Y" in S)
            p = p_treat(cfg, x, "pi" in S and cfg.deploy)
            r = r_hat(cfg, x)
            out[S] = float(np.mean(r ** 2 + (1 - 2 * r) * (q0 + p * (q1 - q0))))
    return out


def outcome_model(kind, x, a, y):
    feats = np.column_stack([x, a])
    if kind == "logistic":
        model = LogisticRegression(C=1e6, max_iter=2000).fit(feats, y)
    else:
        model = HistGradientBoostingClassifier(max_iter=200, learning_rate=0.1,
                                               random_state=0).fit(feats, y)

    def mu(xx, aa):
        return model.predict_proba(np.column_stack([xx, np.full(len(xx), aa) if np.isscalar(aa) else aa]))[:, 1]
    return mu


def pivot_policy_term(cfg, mu, target):
    """Repeated regression: pseudo-labels at the target's observed (X, A) for pi1, g-formula with pi0."""
    x, a, p0 = target["x"], target["a"], target["p0"]
    r = r_hat(cfg, x)
    risk_pi1 = np.mean(r ** 2 + (1 - 2 * r) * mu(x, a))
    risk_pi0 = np.mean(r ** 2 + (1 - 2 * r) * (p0 * mu(x, 1.0) + (1 - p0) * mu(x, 0.0)))
    return float(risk_pi1 - risk_pi0)


def run(seeds=100, n=20_000, n_truth=4_000_000, root=2026121501):
    result = {"design": __doc__.strip().splitlines()[0],
              "parameters": {"replicates_per_row": seeds, "n_per_environment": n, "n_truth": n_truth,
                             "root_seed": root, "randomised_arm_fraction": 0.3,
                             "outcome_models": ["logistic (correctly specified)",
                                                "gradient boosting (HistGradientBoostingClassifier, 200 iterations)"]},
              "rows": []}
    for index, (name, kw) in enumerate(ROWS):
        cfg = make_cfg(**kw)
        truth = truth_E3_decomp(truth_values_expected(cfg, n_truth, seed_block(root, EXPERIMENT, index, 999_999)))
        runs = []
        for rep in range(seeds):
            rng = np.random.default_rng(seed_block(root, EXPERIMENT, index, rep))
            s0 = sample_po(cfg, set(), n, rng)
            s1 = sample_po(cfg, set(PLAYERS), n, rng, control_frac=0.3)
            dep = {k: v[s1["arm"] == 1] for k, v in s1.items() if isinstance(v, np.ndarray)}
            row = {"arm": E3(cfg, s0, s1, "rollout")["pi"]}
            for kind in ("logistic", "boosting"):
                row[f"cross_{kind}"] = pivot_policy_term(cfg, outcome_model(kind, s0["x"], s0["a"], s0["y"]), dep)
                row[f"within_{kind}"] = pivot_policy_term(cfg, outcome_model(kind, dep["x"], dep["a"], dep["y"]), dep)
            runs.append(row)
        keys = list(runs[0])
        summary = {k: summarize([r[k] for r in runs], truth["pi"], seed=index) for k in keys}
        for k in keys:
            summary[k]["rel_bias"] = summary[k]["bias"] / truth["pi"]
        result["rows"].append({"row": name, "truth_policy_term": truth["pi"], "truth_decomposition": truth,
                               "summary": summary,
                               "runs": {k: [r[k] for r in runs] for k in keys}})
        print(f"{name}: target {truth['pi']:+.4f}", flush=True)
        for k in keys:
            s = summary[k]
            print(f"  {k:18s} {s['mean']:+.4f} [{s['ci95'][0]:+.4f}, {s['ci95'][1]:+.4f}]"
                  f"  SD {s['sd']:.4f}  bias {100 * s['rel_bias']:+.1f}%", flush=True)
    return result


LABELS = (("arm", "Randomised unalerted arm (proposed)"),
          ("within_logistic", "Pivot within $e_1$, logistic"),
          ("within_boosting", "Pivot within $e_1$, boosting"),
          ("cross_logistic", "Pivot across periods, logistic"),
          ("cross_boosting", "Pivot across periods, boosting"))
HEADS = {"S3": "S3", "S3, eps=0": r"S3, $\varepsilon{=}0$", "S4": "S4",
         "S4, outcome shift -0.6": r"S4, $\delta_Y{=}{-}0.6$"}


def table(result, path):
    """LaTeX table: relative bias of the policy term (%) and single-run SD (x 1e-3)."""
    rows = result["rows"]
    lines = ["% generated by sim2/exp_I_boeken.py; do not edit by hand",
             r"\begin{table}[t]", r"\centering\scriptsize", r"\setlength{\tabcolsep}{3pt}",
             r"\caption{Policy term $\Delta_\pi$ by the domain-pivot estimator of "
             r"\citet{boeken2024evaluating} and by the randomised arm, on the same samples: bias "
             r"relative to the target (\%), with the single-run SD ($\times 10^{-3}$) in brackets. "
             f"{result['parameters']['replicates_per_row']} independent replicates per column, "
             r"$n = 20{,}000$ per environment. Targets: "
             + ", ".join(f"{HEADS[r['row']]} ${r['truth_policy_term']:+.4f}$" for r in rows) + ".}",
             r"\label{tab:pivot}", r"\resizebox{\columnwidth}{!}{%",
             r"\begin{tabular}{l" + "r" * len(rows) + "}", r"\toprule",
             "Estimator & " + " & ".join(HEADS[r["row"]] for r in rows) + r"\\", r"\midrule"]
    for key, label in LABELS:
        cells = []
        for r in rows:
            s = r["summary"][key]
            cells.append(f"${100 * s['rel_bias']:+.1f}$ (${1000 * s['sd']:.1f}$)")
        lines.append(label + " & " + " & ".join(cells) + r"\\")
    lines += [r"\bottomrule", r"\end{tabular}", "}", r"\end{table}", ""]
    Path(path).write_text("\n".join(lines))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seeds", type=int, default=100)
    parser.add_argument("--n", type=int, default=20_000)
    parser.add_argument("--n-truth", type=int, default=4_000_000)
    parser.add_argument("--output", default="merged_expI_boeken.json")
    args = parser.parse_args()
    result = run(args.seeds, args.n, args.n_truth)
    write_json(args.output, result)
    table(result, Path(__file__).resolve().parents[1] / "aaai" / "tables" / "e8_pivot.tex")
    print(f"Wrote {args.output} and aaai/tables/e8_pivot.tex")


if __name__ == "__main__":
    main()
