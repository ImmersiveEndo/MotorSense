"""Personal tremor model: learns from your own reviews of flagged moments.

Each resting-tremor flag you answer with "Yes, it was" or "No, it wasn't"
becomes a labelled example. Once there are enough (MIN_LABELS, with at least
MIN_PER_CLASS of each answer), a small logistic-regression model learns which
combinations of tremor size, rhythm, frequency and steadiness *you* consider
real tremor.

How it is used:
  * every new resting-tremor flag shows "Based on your previous answers: X%"
  * an 'uncertain' flag it is very sure you'd dismiss (< SUPPRESS_P) isn't shown
  * an 'uncertain' flag it is very sure you'd confirm (> UPGRADE_P) becomes 'likely'
  * it never hides a 'likely' flag, so it can't learn its way into hiding
    strong tremor

Plain numpy (no machine-learning library), so the app stays small. Accuracy is
estimated with leave-one-out: each answer is predicted by a model trained on
all the *other* answers.
"""

import json
import math
import time

import numpy as np

MIN_LABELS = 20
MIN_PER_CLASS = 5
SUPPRESS_P = 0.15
UPGRADE_P = 0.90
L2 = 1.0
FEATURES = ("log_rms", "ratio", "rhythm", "peak_hz", "log_jitter", "duration")


def feature_vector(details):
    try:
        return [
            math.log(max(details["tremor_rms_mm"], 1e-4)),
            float(details["tremor_band_ratio"]),
            float(details["tremor_rhythm"]),      # flags from before 0.5.2 don't have it: skipped
            float(details["tremor_peak_hz"]),
            math.log(max(details.get("jitter_rms_mm") or details["tremor_rms_mm"], 1e-4)),
            float(details.get("duration_s") or 1.0),
        ]
    except (KeyError, TypeError, ValueError):
        return None


def training_data(conn):
    rows = conn.execute("SELECT details_json, review FROM flags WHERE kind='hold_tremor'"
                        " AND review IN ('tremor', 'not_tremor')").fetchall()
    X, y = [], []
    for details, review in rows:
        v = feature_vector(json.loads(details or "{}"))
        if v is not None:
            X.append(v)
            y.append(1.0 if review == "tremor" else 0.0)
    return np.array(X, float).reshape(-1, len(FEATURES)), np.array(y)


def _fit(X, y, iters=500):
    mean, std = X.mean(axis=0), X.std(axis=0)
    std[std < 1e-9] = 1.0
    Z = (X - mean) / std
    w, b = np.zeros(Z.shape[1]), 0.0
    lr = 0.5
    for _ in range(iters):           # full-batch gradient descent; small data, converges fast
        p = 1 / (1 + np.exp(-(Z @ w + b)))
        g = p - y
        w -= lr * (Z.T @ g / len(y) + L2 * w / len(y))
        b -= lr * g.mean()
    return {"w": w.tolist(), "b": float(b), "mean": mean.tolist(), "std": std.tolist()}


def predict_vector(model, v):
    z = (np.array(v) - np.array(model["mean"])) / np.array(model["std"])
    return float(1 / (1 + np.exp(-(z @ np.array(model["w"]) + model["b"]))))


def predict(model, details):
    v = feature_vector(details)
    return None if model is None or v is None else predict_vector(model, v)


def train(conn):
    """Fit on all labelled flags. Returns the model dict, or None if there aren't enough answers."""
    X, y = training_data(conn)
    if len(y) < MIN_LABELS or y.sum() < MIN_PER_CLASS or (len(y) - y.sum()) < MIN_PER_CLASS:
        return None
    correct = 0
    for i in range(len(y)):                              # leave-one-out accuracy
        keep = np.arange(len(y)) != i
        m = _fit(X[keep], y[keep], iters=300)
        correct += (predict_vector(m, X[i]) >= 0.5) == bool(y[i])
    model = _fit(X, y)
    model.update(n=int(len(y)), n_tremor=int(y.sum()), accuracy=correct / len(y), trained_at=time.time(),
                 features=list(FEATURES))
    return model


def load(conn):
    row = conn.execute("SELECT value FROM meta WHERE key='tremor_model'").fetchone()
    model = json.loads(row[0]) if row else None
    return model if model is None or model.get("features") == list(FEATURES) else None


def save(conn, model):
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('tremor_model', ?)", (json.dumps(model),))
    conn.commit()


def refresh(conn):
    """Retrain if the number of answers changed. Returns the current model (or None)."""
    current = load(conn)
    X, y = training_data(conn)
    if current is not None and current.get("n") == len(y) and current.get("features") == list(FEATURES):
        return current                    # (a model from an older version, with other inputs, is retrained)
    model = train(conn)
    if model is None:
        conn.execute("DELETE FROM meta WHERE key='tremor_model'")
        conn.commit()
    else:
        save(conn, model)
    return model


def status_text(conn):
    model = load(conn)
    X, y = training_data(conn)
    if model is None:
        need = max(0, MIN_LABELS - len(y))
        yes, no = int(y.sum()), int(len(y) - y.sum())
        return (f"Personal tremor model: learning from your answers ({len(y)} so far: {yes} yes, {no} no). "
                f"It starts after {MIN_LABELS} answers with at least {MIN_PER_CLASS} of each"
                + (f" ({need} more needed)." if need else "."))
    return (f"Personal tremor model: trained on {model['n']} of your answers; it would have matched "
            f"{model['accuracy'] * 100:.0f}% of them.")
