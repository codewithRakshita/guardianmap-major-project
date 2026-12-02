# ==========================================
# GuardianMap - ML Safety Prediction
# Optimized complete replacement
# ==========================================

from datetime import datetime
from pathlib import Path
from threading import Lock

import joblib


# ------------------------------------------
# Model configuration and cached loading
# ------------------------------------------

MODEL_PATH = (
    Path(__file__).resolve().parent.parent.parent
    / "ml_models"
    / "guardian_safety_model.joblib"
)

_model_data = None
_model_load_lock = Lock()


def load_model():
    """
    Load the trained GuardianMap model once per Python process.

    The lock prevents two simultaneous first requests from loading
    the same model more than once.
    """
    global _model_data

    if _model_data is None:
        with _model_load_lock:
            # Check again after acquiring the lock.
            if _model_data is None:
                if not MODEL_PATH.is_file():
                    raise FileNotFoundError(
                        f"Safety ML model not found: {MODEL_PATH}"
                    )

                loaded_data = joblib.load(MODEL_PATH)

                if not isinstance(loaded_data, dict):
                    raise TypeError(
                        "The safety model file must contain a dictionary "
                        "with 'model' and 'feature_names'."
                    )

                if "model" not in loaded_data:
                    raise KeyError(
                        "The safety model file does not contain a 'model' entry."
                    )

                if "feature_names" not in loaded_data:
                    raise KeyError(
                        "The safety model file does not contain 'feature_names'."
                    )

                if not loaded_data["feature_names"]:
                    raise ValueError(
                        "The safety model feature_names list is empty."
                    )

                _model_data = loaded_data

    return _model_data


# ------------------------------------------
# Feature extraction
# ------------------------------------------

def extract_features(
    route,
    reports=None,
    current_hour=None,
    safe_place_count=0
):
    """
    Build the exact feature names expected by the trained model.

    Keep these feature names and meanings aligned with the training
    dataset. Do not add or rename features without retraining the model.
    """
    if reports is None:
        reports = []

    distance = float(route.get("distance_km", 0) or 0)

    report_count = len(reports)

    verified_reports = 0
    total_severity = 0
    report_distances = []

    for report in reports:
        if getattr(report, "verified", False):
            verified_reports += 1

        severity = getattr(report, "severity", 3)
        total_severity += int(severity or 3)

        distance_from_route = getattr(
            report,
            "distance_from_route_km",
            None
        )

        if distance_from_route is not None:
            try:
                report_distances.append(float(distance_from_route))
            except (TypeError, ValueError):
                # Ignore malformed optional distance values.
                pass

    average_severity = (
        total_severity / report_count
        if report_count
        else 0
    )

    if report_distances:
        nearest_report_distance = min(report_distances)
        average_report_distance = (
            sum(report_distances) / len(report_distances)
        )
    else:
        # Preserve the original training feature convention.
        nearest_report_distance = 0
        average_report_distance = 0

    if current_hour is None:
        current_hour = datetime.now().hour

    current_hour = int(current_hour)

    late_night = current_hour >= 22 or current_hour < 5
    evening = 19 <= current_hour < 22

    return {
        "distance_km": round(distance, 2),
        "report_count": report_count,
        "verified_reports": verified_reports,
        "average_severity": round(average_severity, 2),
        "nearest_report_distance_km": round(
            nearest_report_distance, 3
        ),
        "average_report_distance_km": round(
            average_report_distance, 3
        ),
        "safe_place_count": int(safe_place_count or 0),
        "current_hour": current_hour,
        "late_night": int(late_night),
        "evening": int(evening)
    }


# ------------------------------------------
# Convert ML class to risk level
# ------------------------------------------

def risk_from_prediction(prediction):
    mapping = {
        0: "Low",
        1: "Moderate",
        2: "High"
    }

    try:
        return mapping.get(int(prediction), "Moderate")
    except (TypeError, ValueError):
        return "Moderate"


# ------------------------------------------
# Convert probabilities to safety score
# ------------------------------------------

def score_from_risk(risk_level, probabilities=None):
    """
    Calculate a 0-100 advisory score from the model's class
    probabilities. These values are model estimates, not guarantees.
    """
    if probabilities is not None:
        low_probability = probabilities.get("Low", 0.0)
        moderate_probability = probabilities.get("Moderate", 0.0)
        high_probability = probabilities.get("High", 0.0)

        score = (
            low_probability * 90
            + moderate_probability * 60
            + high_probability * 25
        )

        return max(0, min(100, round(score)))

    if risk_level == "Low":
        return 85

    if risk_level == "Moderate":
        return 60

    return 30


# ------------------------------------------
# Main ML prediction
# ------------------------------------------

def predict_safety(features):
    """
    Run one model inference per route.

    RandomForestClassifier.predict() and predict_proba() can each
    traverse the forest. When predict_proba() is available, its highest
    probability class is also the predicted class, so one call is enough.
    """
    model_data = load_model()
    model = model_data["model"]
    feature_names = model_data["feature_names"]

    try:
        feature_vector = [
            features[name]
            for name in feature_names
        ]
    except KeyError as exc:
        raise KeyError(
            f"Missing feature required by the trained safety model: {exc}"
        ) from exc

    probabilities = None

    if hasattr(model, "predict_proba"):
        probability_values = model.predict_proba(
            [feature_vector]
        )[0]

        classes = getattr(model, "classes_", None)

        if classes is None:
            # Unusual estimator: retain compatibility with predict().
            prediction = model.predict([feature_vector])[0]
        else:
            # Match the class with the highest predicted probability.
            best_index = max(
                range(len(probability_values)),
                key=lambda index: probability_values[index]
            )
            prediction = classes[best_index]

            probabilities = {}
            for class_value, probability in zip(
                classes, probability_values
            ):
                class_risk = risk_from_prediction(class_value)
                probabilities[class_risk] = float(probability)
    else:
        prediction = model.predict([feature_vector])[0]

    risk_level = risk_from_prediction(prediction)

    safety_score = score_from_risk(
        risk_level,
        probabilities
    )

    reasons = []

    if features["report_count"] > 0:
        reasons.append(
            f'{features["report_count"]} safety report(s) were considered'
        )

    if features["verified_reports"] > 0:
        reasons.append(
            f'{features["verified_reports"]} report(s) are marked as verified'
        )

    if features["average_severity"] >= 4:
        reasons.append(
            "reported incidents have relatively high severity"
        )

    if features["nearest_report_distance_km"] > 0:
        reasons.append(
            "safety reports were detected near the route"
        )

    if features["late_night"]:
        reasons.append("late-night travel is being considered")
    elif features["evening"]:
        reasons.append("evening travel is being considered")

    if features["safe_place_count"] > 0:
        reasons.append(
            f'{features["safe_place_count"]} nearby safe place(s) were considered'
        )

    if not reasons:
        reasons.append("no significant risk indicators were available")

    explanation = (
        "GuardianMap ML safety assessment. "
        "This is an advisory estimate and is not a guarantee of personal safety. "
        + ". ".join(reasons)
        + "."
    )

    return {
        "safety_score": safety_score,
        "risk_level": risk_level,
        "features": features,
        "explanation": explanation,
        "ml_prediction": int(prediction),
        "ml_probabilities": probabilities
    }


# ------------------------------------------
# Public function used by GuardianMap
# ------------------------------------------

def assess_route_safety(
    route,
    reports=None,
    current_hour=None,
    safe_place_count=0
):
    features = extract_features(
        route=route,
        reports=reports,
        current_hour=current_hour,
        safe_place_count=safe_place_count
    )

    return predict_safety(features)
