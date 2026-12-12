from flask import Blueprint, render_template, request, session

from . import db
from .auth import get_authorized_staff_user
from .services import tracking
from .services.login_rate_limiter import tracking_rate_limiter

main = Blueprint("main", __name__)


@main.route("/")
def home():
    return render_template("home.html")


@main.route("/track")
def track():
    raw = request.args.get("tn", "").strip()
    if not raw:
        return render_template("track.html", state="empty", tn="")
    if not tracking.is_valid_format(raw):
        return render_template("track.html", state="invalid", tn=raw)

    staff_user = None
    if "user_id" in session:
        try:
            staff_user = get_authorized_staff_user()
        except db.DatabaseError:
            staff_user = None

    if staff_user is None:
        # Configure trusted proxy handling before deployment; never trust X-Forwarded-For here.
        if not tracking_rate_limiter.allow(request.remote_addr):
            return render_template("track.html", state="ratelimited", tn=raw), 429

    result = tracking.get_tracking(raw)
    if result is None:
        return render_template("track.html", state="notfound", tn=raw)

    if staff_user is None:
        parcel = result["parcel"]
        public_events = [{
            "status": event["status"],
            "label": event["label"],
            "logged_at": event["logged_at"],
        } for event in result["events"]]
        public_result = {
            "parcel": {
                "tracking_number": parcel["tracking_number"],
                "current_status": parcel["current_status"],
                "origin_city": parcel["origin_city"],
                "dest_city": parcel["dest_city"],
            },
            "events": public_events,
            "latest": public_events[-1] if public_events else None,
        }
        return render_template("track.html", state="found", tn=raw,
                               staff_view=False, **public_result)

    return render_template("track.html", state="found", tn=raw,
                           staff_view=True, **result)


@main.route("/healthz")
def healthz():
    return {"status": "ok"}, 200
